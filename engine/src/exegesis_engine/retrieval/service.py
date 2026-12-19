"""
Retrieval Service implementation for the exegesis engine.

Coordinates full-text search (FTS) strategies, vector/embeddings fallback,
hybrid result merging, lifecycle filters, and basket-promotion/retrieval provenance.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Mapping
import logging
import hashlib
import hmac
import json
import sqlite3
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import date, datetime, timezone as _tz
from pathlib import Path
from typing import Iterator, TypeVar, cast

UTC = _tz.utc

from exegesis_engine.audit import AuditLog
from exegesis_engine.retrieval import fingerprints as _fp

from exegesis_engine.retrieval.facade import (
    FTS_FIRST_POLICY,
    FTSStrategy,
    retrieval_policy_snapshot,
)
from exegesis_engine.retrieval.constants import (
    RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES as _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES,
    SOURCE_REF_KEYS as _SOURCE_REF_KEYS,
    SUPPORTED_CONFIDENTIALITY_PROFILES as _SUPPORTED_CONFIDENTIALITY_PROFILES,
    # retrieval.helpers imports this name from here.
    SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES as _SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES,  # noqa: F401
    FTS_MIN_SHORTLIST_ROWS as _FTS_MIN_SHORTLIST_ROWS,
    basket_item_id_for_excerpt as _basket_item_id_for_excerpt,
    fts_candidate_scan_limit as _fts_candidate_scan_limit,
    fts_shortlist_limit as _fts_shortlist_limit,
)
from exegesis_engine.retrieval.interface import (
    DocumentAuthority,
    RetrievalCacheStorage,
    SemanticSearchStrategy,
    StrategyRun,
)
from exegesis_engine.retrieval.models import (
    RetrievalConstraints,
    RetrievalDocHit,
    RetrievalHit,
    RetrievalQuery,
    _FTS_SOURCE_STRATEGY,
    _SUPPORTED_RESULT_SOURCE_STRATEGIES,
    _SUPPORTED_RETRIEVAL_INTENTS,
    _VECTOR_SOURCE_STRATEGY,
    _canonicalize_doc_types,
    _date_range_list,
    _normalize_document_id,
    _normalize_supported_value,  # noqa: F401  (tests import it from this module)
    _optional_text,
    _parse_date_constraint_value,
    _query_constraints_snapshot,
    _query_fingerprint,
    _require_document_label,
    _required_compact_text,
)
from exegesis_engine.retrieval.policy import HYBRID_POLICY, completed_strategy_ids
from exegesis_engine.retrieval.provenance_records import (
    CandidateEvidenceRef,
    DocHitProvenance,
    DocumentExcerptProvenance,
    DocumentFingerprintClaims,
    ExcerptFingerprintClaims,
    KeywordHitProvenance,
    read_live_citations,
)
from exegesis_engine.retrieval import cache_storage as _cache_storage
from exegesis_engine.retrieval.cache_storage import (
    _DOC_META_FILE,
    _RETRIEVAL_DIR,
    MemoryCacheStorage,
    _ensure_private_directory,
)
# The cache layout lived in this module; the trust service and tests still
# import these names from it.
from exegesis_engine.retrieval.cache_storage import (  # noqa: F401
    _DOC_BLOBS,
    _DOCUMENT_UPDATE_LOCK_FILE,
    _FTS_DB_FILE,
    _FTS_DB_LOCK_FILE,
)
from exegesis_engine.retrieval import excerpt_lookup as _excerpt_lookup
from exegesis_engine.retrieval import hybrid as _hybrid
from exegesis_engine.retrieval.hybrid import (
    _HYBRID_EXACT_FTS_SCORE_CLOSE_DELTA,
    _RECOGNIZED_READING_ORDER_KEYS,
    _reciprocal_rank_score,
    _safe_float,
)
from exegesis_engine.retrieval.results import RetrievalResult, _RetrievalRun, _citation_status
from exegesis_engine.retrieval import promotion as _promotion
from exegesis_engine.retrieval.promotion import (
    _DEFAULT_DOC_LIFECYCLE_STATUS,
    _LIFECYCLE_TRANSITION_KEYS,
    _basket_item_add_kwargs_from_promotion_item,
    _basket_item_ids_from_hits,
    _basket_item_ids_from_items,
    _doc_source_record_from_excerpt_citation,
    _first_optional_ref_text,
    _first_optional_text,
    _first_text_as_stored,
    _hit_fingerprint_lists,
    _normalize_lifecycle_status,
    _optional_ref_text,
    _present_text_values,
    _provenance_text_hash,
    _source_type_from_provenance,
    _with_promotion_item_fingerprint,
)
# The promotion rules lived in this module; retrieval.bundles, retrieval.helpers
# and tests still import these names from it.
from exegesis_engine.retrieval.promotion import (  # noqa: F401
    _ALLOWED_BASKET_PROMOTION_ITEM_KEYS,
    _ALLOWED_DOC_SOURCE_RECORD_KEYS,
    _BASKET_PROMOTION_ITEM_KEY_KINDS,
    _DOC_SOURCE_RECORD_KEY_KINDS,
    _FTS_RESULT_BASKET_PROMOTION_SOURCE,
    _PROMOTION_FIELD_VOCABULARIES,
    _PROMOTION_MAPPING_KEY_KINDS,
    _PROMOTION_TEXT_MAX_CHARS,
    _basket_item_add_kwargs_from_promotion_items,
    _shares_promotion_memo,
)
from exegesis_engine.retrieval.payload import (
    RETRIEVAL_DEMO_PATH_STEPS,
    # The two link builders are used by retrieval.bundles; tests import them
    # from this module, so they stay importable here.
    _accepted_model_run_links_from_basket_items,  # noqa: F401
    _basket_promotion_links_from_items,  # noqa: F401
)
from exegesis_engine.services.confidentiality_profile import enforces_confidentiality, is_confidentiality_profile

logger = logging.getLogger(__name__)

# Set after the first invalid stored lifecycle status is logged in this process.
_INVALID_LIFECYCLE_STATUS_LOGGED = threading.Event()

# Domain label for the subkey that keys title pseudonyms.
_TITLE_PSEUDONYM_KEY_LABEL = b"exegesis.retrieval.title_pseudonym.v1"

_FTS_SEGMENT_CHARS = 400
_FTS_SEGMENT_OVERLAP_CHARS = 80
_FTS_BOUNDARY_SCAN_CHARS = 40
# SQL function registered on every keyword-query connection.  The exact-phrase
# rank is computed in SQL (it orders and limits the rows) against a phrase
# folded by str.casefold; SQLite's lower() folds ASCII only, so the text is
# folded by the same Python rule instead.
_SQL_CASEFOLD_FUNCTION = "exegesis_casefold"
_SQL_SOURCE_BINDING_FUNCTION = "exegesis_source_binding_matches"
# A document-id list bound as one JSON-array parameter.  The candidate list of
# a hybrid search is every active document of the project, so binding one
# parameter per id would make every keyword search fail once a project passes
# SQLite's host-parameter limit.  json_each reads the list inside the query,
# so nothing is staged in a temporary table that could spill to disk.
_SQL_DOC_ID_LIST = "(SELECT value FROM json_each(?))"
_RECOGNIZED_DOC_REF_KEYS = (
    *_SOURCE_REF_KEYS,
    "section_id",
    "section",
    "section_title",
    "page",
    "page_number",
    *_RECOGNIZED_READING_ORDER_KEYS,
)


_FTS_ONLY_QUERY_PREFIXES = (
    "force-exact-only:",
    "literal-phrase-only:",
    "exact-phrase-only:",
    "force-literal-only:",
    "force-fts-only:",
    "exact-phrase:",
    "literal-phrase:",
    "force-literal:",
    "literal-first:",
    "force-exact:",
    "exact-first:",
    "exact-only:",
    "fts-first:",
    "force-fts:",
    "fts-only:",
    "literal-only:",
    "literal:",
    "keyword:",
    "exact:",
    "fts:",
)
# Longest first, so that a prefix is never matched by a shorter one it starts with.
_FTS_ONLY_QUERY_PREFIXES_LONGEST_FIRST = tuple(sorted(_FTS_ONLY_QUERY_PREFIXES, key=len, reverse=True))


class RetrievalStrategyUnavailableError(RuntimeError):
    """A strategy failure whose message is fixed text, safe to record.

    The retrieval result, its audit event and the log record why a strategy
    did not run.  An arbitrary exception from the store, the extension or a
    model runtime can quote a local path or an identifier, so only its type
    is recorded; a strategy that wants to explain itself raises this class
    with a message that carries no such detail.
    """


def _strategy_failure_detail(error: BaseException) -> str:
    """Describe a strategy failure without the text of an arbitrary exception."""
    if isinstance(error, RetrievalStrategyUnavailableError):
        return f"{type(error).__name__}: {error}"
    return type(error).__name__


def _sql_doc_id_list(doc_ids: Iterable[str]) -> str:
    """Encode document ids as the single parameter of _SQL_DOC_ID_LIST."""
    return json.dumps([str(doc_id) for doc_id in doc_ids])


def _sql_casefold(value: object) -> object:
    """Fold text in SQL by the rule the query phrase is folded with."""
    return value.casefold() if isinstance(value, str) else value


def _excerpt_structure_refs(
    doc_meta: Mapping[str, object],
    *,
    excerpt_id: str,
    char_start: int,
    char_end: int,
) -> tuple[dict[str, object], dict[str, str]]:
    """Resolve the reference and structure keys a keyword row's provenance carries.

    Per-excerpt refs (``excerpt_refs`` keyed by excerpt id, then by
    ``start:end``) take precedence; a field they do not define falls back to
    the document-level value.  ``source_ref_scope`` records, for each source
    ref, whether it came from the excerpt or the document, so readers can tell
    exact per-excerpt links from document-level fallbacks.  The section, page
    and reading order are then normalized as provenance records them.

    Returns the resolved keys in the order provenance records them, and the
    source ref scope.  Only document metadata is read, so a caller can tell a
    row's section and page before building the rest of its provenance.
    """
    excerpt_refs = doc_meta.get("excerpt_refs")
    exc_ref_dict: Mapping[str, object] = {}
    if isinstance(excerpt_refs, dict) and excerpt_refs:
        for key in (excerpt_id, f"{char_start}:{char_end}"):
            candidate = excerpt_refs.get(key)
            if isinstance(candidate, dict):
                exc_ref_dict = candidate
                break

    refs: dict[str, object] = {}
    source_ref_scope: dict[str, str] = {}
    for ref_key in _RECOGNIZED_DOC_REF_KEYS:
        scope = "excerpt"
        val = _optional_ref_text(exc_ref_dict.get(ref_key))
        if val is None:
            scope = "document"
            val = _optional_ref_text(doc_meta.get(ref_key))
        if val is not None:
            refs[ref_key] = val
            if ref_key in _SOURCE_REF_KEYS:
                source_ref_scope[ref_key] = scope

    sec_id = refs.get("section_id") or refs.get("section") or refs.get("section_title")
    if isinstance(sec_id, str) and sec_id.strip():
        refs["section_id"] = sec_id.strip()

    raw_page = refs.get("page_number") or refs.get("page")
    if raw_page is not None:
        try:
            page_int = int(str(raw_page).strip())
            if page_int > 0:
                refs["page_number"] = page_int
        except (ValueError, TypeError):
            pass

    raw_order = None
    for order_key in _RECOGNIZED_READING_ORDER_KEYS:
        if order_key in exc_ref_dict:
            raw_order = exc_ref_dict[order_key]
            break
        if order_key in doc_meta:
            raw_order = doc_meta[order_key]
            break
    if raw_order is not None:
        try:
            refs["reading_order"] = int(str(raw_order).strip())
        except (ValueError, TypeError):
            refs.pop("reading_order", None)
    return refs, source_ref_scope


def _excerpt_structure_span(
    refs: Mapping[str, object],
    *,
    char_start: int,
    char_end: int,
) -> dict[str, object]:
    """The span a keyword row's provenance records: its char_range plus its section, page and reading order."""
    span_data: dict[str, object] = {"char_range": {"start": char_start, "end": char_end}}
    if "section_id" in refs:
        span_data["section_id"] = refs["section_id"]
    if "page_number" in refs:
        span_data["page_number"] = refs["page_number"]
        span_data["page"] = refs["page_number"]
    if "reading_order" in refs:
        span_data["reading_order"] = refs["reading_order"]
    return span_data


# The document metadata one retrieval reads, held for its stages: the service
# that took it and the parsed metadata.  See
# RetrievalService._retrieval_doc_meta_view.
_RETRIEVAL_DOC_META_VIEW: ContextVar[tuple[object, dict[str, dict[str, object]]] | None] = ContextVar(
    "exegesis_retrieval_doc_meta_view",
    default=None,
)


_RankedHit = TypeVar("_RankedHit", RetrievalHit, RetrievalDocHit)


class RetrievalService:
    # Score distance within which an exact keyword hit is preferred over an
    # overlapping vector hit; tests narrow it per instance.
    exact_score_close_threshold: float = _HYBRID_EXACT_FTS_SCORE_CLOSE_DELTA

    # The fingerprint and query-text helpers live in ``retrieval.fingerprints``;
    # these names remain for callers outside this module (the application and
    # tests).
    _basket_item_fingerprint = staticmethod(_fp.basket_item_fingerprint)
    _build_doc_identity_fingerprint = staticmethod(_fp.build_doc_identity_fingerprint)
    _build_excerpt_fingerprint = staticmethod(_fp.build_excerpt_fingerprint)
    _build_excerpt_lookup_fingerprint = staticmethod(_fp.build_excerpt_lookup_fingerprint)
    _build_lookup_doc_fingerprint = staticmethod(_fp.build_lookup_doc_fingerprint)
    _canonicalize_span = staticmethod(_fp.canonicalize_span)
    _matched_query_terms = staticmethod(_fp.matched_query_terms)
    _normalized_query_text = staticmethod(_fp.normalized_query_text)
    _query_terms = staticmethod(_fp.query_terms)
    _stable_fingerprint = staticmethod(_fp.stable_fingerprint)
    # The query snapshot helpers live in ``retrieval.models``.
    _query_constraints_snapshot = staticmethod(_query_constraints_snapshot)
    _query_fingerprint = staticmethod(_query_fingerprint)
    # The document source record and promotion item helpers live in
    # ``retrieval.promotion``.
    _doc_source_record_from_values = staticmethod(_promotion._doc_source_record_from_values)
    _doc_source_record_for_hit = staticmethod(_promotion._doc_source_record_for_hit)
    _doc_source_record_from_excerpt_citation = staticmethod(_promotion._doc_source_record_from_excerpt_citation)
    _with_basket_item_fingerprint = staticmethod(_promotion._with_basket_item_fingerprint)
    _with_promotion_item_fingerprint = staticmethod(_promotion._with_promotion_item_fingerprint)
    # The hybrid merge and ranking live in ``retrieval.hybrid``. The merge
    # takes the service and is bound here as a method.
    _normalize_strategy_hit_score = staticmethod(_hybrid._normalize_strategy_hit_score)
    _hit_has_exact_match = staticmethod(_hybrid._hit_has_exact_match)
    _hit_section_identity = staticmethod(_hybrid._hit_section_identity)
    _hit_page_number = staticmethod(_hybrid._hit_page_number)
    _hit_reading_order = staticmethod(_hybrid._hit_reading_order)
    _ranking_sort_key = staticmethod(_hybrid._ranking_sort_key)
    _deduped_hit_index = staticmethod(_hybrid._deduped_hit_index)
    _source_rank_from_provenance = staticmethod(_hybrid._source_rank_from_provenance)
    _hybrid_overlap_source_evidence = staticmethod(_hybrid._hybrid_overlap_source_evidence)
    _should_prefer_overlapping_fts_hit = staticmethod(_hybrid._should_prefer_overlapping_fts_hit)
    _with_overlap_dedupe_provenance = staticmethod(_hybrid._with_overlap_dedupe_provenance)
    _interleave_ranked = staticmethod(_hybrid._interleave_ranked)
    _with_final_output_ranks = staticmethod(_hybrid._with_final_output_ranks)
    _with_run_provenance = staticmethod(_hybrid._with_run_provenance)
    _strategy_run_summary = staticmethod(_hybrid._strategy_run_summary)
    _hybrid_dedupe_summary = staticmethod(_hybrid._hybrid_dedupe_summary)
    _merge_hits = _hybrid._merge_hits
    # The excerpt lookup's payload normaliser lives in ``retrieval.excerpt_lookup``;
    # its functions that read service state are bound here as methods.
    _normalize_excerpt_payload = _excerpt_lookup._normalize_excerpt_payload
    _excerpt_lookup_basket_promotion_item = _excerpt_lookup._excerpt_lookup_basket_promotion_item
    _excerpt_lookup_basket_promotion_bundle = staticmethod(_excerpt_lookup._excerpt_lookup_basket_promotion_bundle)

    # The canonical store that holds the documents, when there is one; see
    # __init__.  Without one the cache's own records are the only authority.
    document_authority: DocumentAuthority | None = None
    _source_bindings: Callable[[], Mapping[str, tuple[str, str]]] | None = None
    _retired_source_bindings: Callable[[Mapping[str, str]], Mapping[str, tuple[str, str]]] | None = None

    def __init__(
        self,
        vault_root: Path,
        *,
        audit_log: AuditLog,
        now_fn=None,
        vector_strategy: SemanticSearchStrategy | None = None,
        document_authority: DocumentAuthority | None = None,
        cache_storage: RetrievalCacheStorage | None = None,
        source_bindings: Callable[[], Mapping[str, tuple[str, str]]] | None = None,
        retired_source_bindings: Callable[[Mapping[str, str]], Mapping[str, tuple[str, str]]] | None = None,
    ) -> None:
        # The semantic strategy hybrid retrieval asks; without one, retrieval
        # is keyword-only.  The product's TrustRetrievalService passes its
        # TrustVectorStrategy; tests pass a scripted one.
        self.vector_strategy = vector_strategy
        # The canonical store the documents live in.  With one, indexing reads
        # a document's text from it, and search, lookup and the candidate list
        # leave out what it no longer holds as active (_withheld_from_retrieval).
        # The product's TrustRetrievalService passes its project store's.
        self.document_authority = document_authority
        self._source_bindings = source_bindings
        self._retired_source_bindings = retired_source_bindings
        self._root = vault_root / _RETRIEVAL_DIR
        _ensure_private_directory(self._root)
        # Where the cache's metadata and keyword index are kept, and the key
        # the metadata is encrypted under.  Without one the cache lives in
        # memory with this instance (MemoryCacheStorage); the product's
        # TrustRetrievalService keeps it with its project.
        self.cache_storage = cache_storage if cache_storage is not None else MemoryCacheStorage(self._root)
        self._audit = audit_log
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._key: bytes | None = self.cache_storage.cache_key()
        self._fts = FTSStrategy(self._run_fts_hits)
        self._retrieval_policy = FTS_FIRST_POLICY

    def add_or_update_document(
        self,
        doc_id: str,
        doc_type: str,
        text: str,
        title_hint: str | None = None,
        metadata: dict[str, object] | None = None,
        *,
        content_updated_at: str | None = None,
    ) -> None:
        """Index a document's content.

        Without a document authority, ``text`` is indexed as given
        (_index_document_content).  With one, the authority's current version
        of the active document labelled ``doc_id`` is indexed instead and
        ``text`` and ``content_updated_at`` are not used: the version's
        content, its version id (as ``doc_version``) and the time the store
        recorded it, which is the document's date also for a cache built
        from scratch (an unchanged save adds no version).  The document is
        then recorded as current, because the store, not a retired cache row
        under the same name, decides whether it is active.  A label the cache
        cannot hold unchanged, or one no active document has, is not indexed.
        """
        authority = self.document_authority
        if authority is None:
            self._index_document_content(
                doc_id, doc_type, text, title_hint, metadata, content_updated_at=content_updated_at
            )
            return
        if not self._label_is_representable(doc_id):
            logger.warning("A document label the search index cannot hold was left out of search")
            return
        snapshot = authority.current_version(doc_id)
        if snapshot is None:
            return
        created_at = snapshot.get("created_at")
        self._index_document_content(
            doc_id,
            doc_type,
            snapshot["content"],
            title_hint,
            {**(metadata or {}), "doc_version": snapshot["version_id"]},
            content_updated_at=created_at if isinstance(created_at, str) else None,
            source_binding=snapshot.get("source_binding"),
        )
        self.mark_document_lifecycle(doc_id, "current")

    def _index_document_content(
        self,
        doc_id: str,
        doc_type: str,
        text: str,
        title_hint: str | None = None,
        metadata: Mapping[str, object] | None = None,
        *,
        content_updated_at: str | None = None,
        source_binding: str | None = None,
    ) -> None:
        """Persist document content without implicitly restoring its lifecycle.

        Re-indexing an existing document must not make trashed or logically
        deleted content visible again.  Callers that intend to restore a
        document must record that explicit lifecycle transition separately.

        ``content_updated_at`` is the ISO timestamp at which a canonical store
        recorded this content.  When given, it is the document's date for a
        date-range constraint; otherwise the date is the time the cache first
        saw this content.
        """
        normalized_doc_id = self._normalize_and_validate_doc_id(doc_id)
        normalized_doc_type = _required_compact_text(doc_type, field_name="doc_type").casefold()
        content = text.encode("utf-8")
        source_hash = hashlib.sha256(content).hexdigest()
        # Keep the metadata, lifecycle state, and FTS update in one
        # interprocess transaction.  In particular, metadata must be loaded
        # only after acquiring this lock: merging a stale pre-lock snapshot can
        # discard another writer's document record or lifecycle transition.
        # No copy of the document's text is kept beside the keyword rows.
        with self._document_update_transaction():
            meta = self._load_doc_meta()
            existing_meta = meta.get(normalized_doc_id)
            lifecycle_status = (
                self._doc_lifecycle_status(existing_meta)
                if existing_meta is not None
                else _DEFAULT_DOC_LIFECYCLE_STATUS
            )
            updated_meta = {
                "doc_id": normalized_doc_id,
                "doc_type": normalized_doc_type,
                "title_hint": title_hint,
                "source_hash": source_hash,
                "size_bytes": len(content),
                "lifecycle_status": lifecycle_status,
                "updated_at": self._now_fn().isoformat(),
            }
            retracted_doc_ref_keys: set[str] = set()
            if metadata:
                for ref_key in _RECOGNIZED_DOC_REF_KEYS:
                    if ref_key in metadata:
                        ref_text = _optional_ref_text(metadata[ref_key])
                        if ref_text is not None:
                            updated_meta[ref_key] = ref_text
                        else:
                            retracted_doc_ref_keys.add(ref_key)

                if "excerpt_refs" in metadata:
                    raw_excerpt_refs = metadata["excerpt_refs"]
                    if raw_excerpt_refs is None or (isinstance(raw_excerpt_refs, dict) and not raw_excerpt_refs):
                        updated_meta["excerpt_refs"] = {}
                    elif isinstance(raw_excerpt_refs, dict):
                        clean_excerpt_refs: dict[str, dict[str, str]] = {}
                        for exc_id, exc_dict in raw_excerpt_refs.items():
                            if isinstance(exc_id, str) and exc_id.strip() and isinstance(exc_dict, dict):
                                clean_dict: dict[str, str] = {}
                                for inner_key in _RECOGNIZED_DOC_REF_KEYS:
                                    inner_text = _optional_ref_text(exc_dict.get(inner_key))
                                    if inner_text is not None:
                                        clean_dict[inner_key] = inner_text
                                clean_excerpt_refs[exc_id.strip()] = clean_dict
                        updated_meta["excerpt_refs"] = clean_excerpt_refs

            if existing_meta is not None and existing_meta.get("source_hash") == source_hash:
                # Re-indexing unchanged content (as every project open does)
                # keeps the time the cache last saw the content change, which
                # is what a date-range constraint compares against.
                if isinstance(existing_meta.get("updated_at"), str) and existing_meta["updated_at"]:
                    updated_meta["updated_at"] = existing_meta["updated_at"]
                for ref_key in _RECOGNIZED_DOC_REF_KEYS:
                    if (
                        ref_key not in updated_meta
                        and ref_key not in retracted_doc_ref_keys
                        and ref_key in existing_meta
                    ):
                        ref_text = _optional_ref_text(existing_meta[ref_key])
                        if ref_text is not None:
                            updated_meta[ref_key] = ref_text

                if "excerpt_refs" not in updated_meta:
                    if metadata is None or "excerpt_refs" not in metadata:
                        if isinstance(existing_meta.get("excerpt_refs"), dict):
                            updated_meta["excerpt_refs"] = copy.deepcopy(existing_meta["excerpt_refs"])
            if existing_meta is not None:
                for lifecycle_key in _LIFECYCLE_TRANSITION_KEYS:
                    if isinstance(existing_meta.get(lifecycle_key), str):
                        updated_meta[lifecycle_key] = existing_meta[lifecycle_key]
            if (
                isinstance(content_updated_at, str)
                and content_updated_at
                and self._parse_date_value(content_updated_at) is not None
            ):
                # The canonical store's own time for this content outranks any
                # time the cache observed, including a date an earlier build
                # of the cache stamped at indexing time.
                updated_meta["updated_at"] = content_updated_at
            if source_binding is not None:
                updated_meta["source_binding"] = source_binding
            meta[normalized_doc_id] = updated_meta
            self._write_encrypted_json(self._root / _DOC_META_FILE, meta)
            self._upsert_fts_entries(
                doc_id=normalized_doc_id, doc_type=normalized_doc_type, title_hint=title_hint,
                text=text, source_binding=source_binding,
            )
            self._fts.clear_cache()

    def mark_document_lifecycle(self, doc_id: str, lifecycle_status: str) -> None:
        """Record document lifecycle state used by normal retrieval filtering."""

        normalized_doc_id = self._normalize_and_validate_doc_id(doc_id)
        normalized_status = _normalize_lifecycle_status(lifecycle_status)
        with self._document_update_transaction():
            meta = self._load_doc_meta()
            if normalized_doc_id not in meta:
                raise KeyError("unknown doc_id")
            existing_meta = meta[normalized_doc_id]
            previous_status = self._doc_lifecycle_status(existing_meta)
            # A repeated lifecycle command must not replace the transition
            # provenance that explains how this document entered its current
            # state, nor append a misleading second transition audit event.
            if previous_status == normalized_status:
                return
            updated_at = self._now_fn().isoformat()
            transition = {
                "doc_id": normalized_doc_id,
                "previous_lifecycle_status": previous_status,
                "lifecycle_status": normalized_status,
                "source_hash": self._doc_source_hash(normalized_doc_id, doc_meta=existing_meta),
                "lifecycle_updated_at": updated_at,
            }
            transition_fingerprint = _fp.stable_fingerprint(transition)
            meta[normalized_doc_id] = {
                **existing_meta,
                "lifecycle_status": normalized_status,
                "lifecycle_updated_at": updated_at,
                "lifecycle_transition_fingerprint": transition_fingerprint,
                "lifecycle_transition_source_hash": transition["source_hash"],
                "lifecycle_previous_status": previous_status,
            }
            self._write_encrypted_json(self._root / _DOC_META_FILE, meta)
            self._fts.clear_cache()
            self._audit.record(
                name="retrieval_document_lifecycle_updated",
                metadata={
                    **transition,
                    "lifecycle_transition_fingerprint": transition_fingerprint,
                },
            )

    def _check_embeddings_available(self) -> tuple[bool, str | None]:
        """Whether the semantic strategy can run, with a fixed reason when it cannot.

        The answer is the vector strategy's own.  Without one, semantic search
        is unavailable and retrieval stays keyword-only.  The reason is fixed
        text because it reaches result diagnostics and warnings.  A caller
        that wants a different semantic search passes a vector strategy
        rather than replacing this method or _run_vector_hits.
        """
        if self.vector_strategy is None:
            return False, "embeddings unavailable: this retrieval service has no semantic search strategy"
        return self.vector_strategy.availability()

    def _run_vector_hits(self, query: RetrievalQuery, candidate_doc_ids: tuple[str, ...]) -> list[RetrievalHit]:
        """The vector strategy's hits among the candidates; none without a strategy."""
        if self.vector_strategy is None:
            return []
        return self.vector_strategy.search(query, candidate_doc_ids)

    def retrieve_fts(self, query: RetrievalQuery) -> RetrievalResult:
        """Run keyword (SQLite FTS) retrieval only; the semantic strategy never runs.

        The product searches through retrieve_auto, which adds the semantic
        strategy when the local index is current.  This entry point is for
        callers that want keyword evidence alone.
        """
        query, fts_only_request_prefix = self._normalized_fts_only_request(query)
        self._fts.clear_cache()
        try:
            return self._run_fts_first_retrieval(
                query,
                fts_only_request_prefix=fts_only_request_prefix,
            )
        finally:
            self._fts.clear_cache()

    @staticmethod
    def _fts_only_query_prefix(query_text: str) -> str | None:
        """Return the explicit FTS-only prefix, preserving it for audit provenance."""

        stripped = query_text.strip()
        normalized = stripped.casefold()
        prefix = next(
            (item for item in _FTS_ONLY_QUERY_PREFIXES_LONGEST_FIRST if normalized.startswith(item)),
            None,
        )
        return stripped[: len(prefix)] if prefix is not None else None

    def _normalized_fts_only_request(self, query: RetrievalQuery) -> tuple[RetrievalQuery, str | None]:
        """Canonicalize a query and remove an explicit FTS-only directive for execution."""

        query_text_stripped = query.query_text.strip()
        fts_only_request_prefix = self._fts_only_query_prefix(query_text_stripped)
        if fts_only_request_prefix is None:
            self._validate_query(query)
            query = self._canonicalize_query_scope(query)
            return query, None
        query = self._canonicalize_query_scope(query)
        literal_query_text = query_text_stripped[len(fts_only_request_prefix) :].strip()
        if not _fp.query_terms(literal_query_text):
            raise ValueError("query_text must include searchable terms after an FTS-only directive")
        normalized_query = replace(
            query,
            query_text=literal_query_text,
        )
        self._validate_query(normalized_query)
        return normalized_query, fts_only_request_prefix

    def retrieve_auto(self, query: RetrievalQuery) -> RetrievalResult:
        return self._retrieve_auto_run(query).detailed_result

    def _retrieve_auto_run(self, query: RetrievalQuery) -> _RetrievalRun:
        """Run audited automatic retrieval without expanding its detail bodies."""
        query, forced_fts_prefix = self._normalized_fts_only_request(query)

        if forced_fts_prefix is not None:
            warning = "embeddings bypassed: FTS-only mode explicitly requested via query prefix"
            logger.info("Hybrid retrieval fallback to FTS: %s", warning)
            return self._run_fts_first_retrieval_snapshot(
                query,
                run_hybrid=False,
                warning=warning,
                fts_only_request_prefix=forced_fts_prefix,
            )

        try:
            available, warning = self._check_embeddings_available()
        except Exception as e:
            available = False
            warning = f"embeddings availability check failed: {_strategy_failure_detail(e)}"

        if available:
            return self._run_fts_first_retrieval_snapshot(query, run_hybrid=True)
        else:
            # FTS-only fallback when embeddings are missing, downloading, or unavailable.
            if not warning:
                warning = "embeddings unavailable: no availability detail"
            logger.info("Hybrid retrieval fallback to FTS: %s", warning)
            return self._run_fts_first_retrieval_snapshot(query, run_hybrid=False, warning=warning)

    def clear_cache(self) -> None:
        """Clear the keyword strategy's query cache."""
        self._fts.clear_cache()

    def fetch_fts_excerpt(self, excerpt_id: str) -> dict[str, object]:
        """Look up one excerpt as retrieve_fts_excerpt does, recorded under this entry point's name."""

        return self._lookup_fts_excerpt(excerpt_id, lookup_entrypoint="fetch_fts_excerpt")

    def retrieve_fts_excerpt(self, excerpt_id: str) -> dict[str, object]:
        """Return an excerpt payload using the canonical FTS-only lookup path."""

        return self._lookup_fts_excerpt(excerpt_id, lookup_entrypoint="retrieve_fts_excerpt")

    def _lookup_fts_excerpt(self, excerpt_id: str, *, lookup_entrypoint: str) -> dict[str, object]:
        excerpt_id = self._normalize_excerpt_id(excerpt_id)
        fts_excerpt = self._find_fts_excerpt(excerpt_id)
        if fts_excerpt is None:
            raise KeyError(f"unknown excerpt_id: {excerpt_id}")
        raw_doc_id = fts_excerpt.get("doc_id")
        if not isinstance(raw_doc_id, str):
            raise ValueError("FTS excerpt row is missing doc_id")
        doc_id = self._normalize_and_validate_doc_id(raw_doc_id)
        row_binding = fts_excerpt.pop("source_binding", None)
        doc_meta = self._require_current_excerpt_source(excerpt_id, doc_id, row_binding, lookup_entrypoint)
        normalized_excerpt = self._normalize_excerpt_payload(
            fts_excerpt,
            source_strategy="fts",
            lookup_resolution="fts",
            verified_doc_meta=doc_meta,
        )
        # Building detailed evidence can overlap with a lifecycle transition.
        # The last check guards publication of the text as well as promotion.
        self._require_current_excerpt_source(excerpt_id, doc_id, row_binding, lookup_entrypoint)
        self._record_excerpt_lookup_audit(
            normalized_excerpt,
            lookup_entrypoint=lookup_entrypoint,
            lookup_resolution="fts",
        )
        return normalized_excerpt

    def _require_current_excerpt_source(
        self,
        excerpt_id: str,
        doc_id: str,
        row_binding: object,
        lookup_entrypoint: str,
    ) -> dict[str, object]:
        # One fresh read supplies both the decision and its audit evidence.
        doc_meta = self._verified_doc_meta().get(doc_id)
        binding_valid = not self._require_keyword_binding or (
            row_binding is not None and doc_meta is not None and row_binding == doc_meta.get("source_binding")
        )
        if doc_meta is not None and binding_valid and self._lookup_source_is_retrievable(doc_id, doc_meta):
            return doc_meta
        self._audit.record(
            name="excerpt_lookup_rejected",
            metadata={
                "excerpt_id": excerpt_id,
                "doc_id": doc_id,
                "lifecycle_status": "missing" if doc_meta is None else self._doc_lifecycle_status(doc_meta),
                "lifecycle_transition_fingerprint": (
                    doc_meta.get("lifecycle_transition_fingerprint") if doc_meta is not None else None
                ),
                "reason": "source_not_retrievable",
                "lookup_entrypoint": lookup_entrypoint,
                "lookup_resolution": "fts",
            },
        )
        raise KeyError(f"unknown excerpt_id: {excerpt_id}")

    def _lookup_source_is_retrievable(self, doc_id: str, doc_meta: dict[str, object] | None) -> bool:
        """Whether a direct excerpt lookup may answer for this document.

        ``doc_meta`` is the document's entry in a metadata read the lookup has
        just taken (None when the document has none).  The cache's lifecycle
        record decides first; a document the authority withholds
        (_withheld_from_retrieval) is refused too, so a lookup answers for the
        same documents a search does.
        """

        return self._doc_meta_is_retrievable(doc_meta) and not self._withheld_from_retrieval((doc_id,))

    def _withheld_from_retrieval(self, doc_ids: tuple[str, ...]) -> set[str]:
        """The ids among ``doc_ids`` that may not be retrieved although the cache allows them.

        Without a document authority the cache's lifecycle record is the only
        authority, so nothing is withheld beyond it.  With one, the keyword
        shortlist, its lifecycle evidence, a document scope and a direct
        lookup leave out what the store no longer holds as active.

        The cache records a lifecycle change only when the application reports
        one for a label it still knows.  The former label of a renamed
        document, and a document trashed or deleted without the cache being
        told, keep their rows and their ``current`` status in the cache, so
        the authority is asked.

        An id is withheld when it is not the label of an active document and
        the authority either has a record under that name or holds the
        version the cache entry was indexed from.  An id the authority has no
        record of at all is left to the cache's own lifecycle record; the
        application adjudicates such material when it is promoted.
        """

        authority = self.document_authority
        doc_ids = tuple(doc_ids)
        if authority is None or not doc_ids:
            return set()
        active = {label for label in authority.active_labels() if self._label_is_representable(label)}
        unlisted = [doc_id for doc_id in doc_ids if doc_id not in active]
        if not unlisted:
            return set()
        meta = self._retrieval_doc_meta()
        withheld: set[str] = set()
        for doc_id in unlisted:
            if authority.has_document_record(doc_id):
                withheld.add(doc_id)
                continue
            version_id = meta.get(doc_id, {}).get("doc_version")
            if isinstance(version_id, str) and version_id.strip() and authority.holds_version(version_id):
                withheld.add(doc_id)
        return withheld

    @staticmethod
    def _label_is_representable(label: str) -> bool:
        """Whether the retrieval layer can key a document by this label unchanged."""
        try:
            _require_document_label(label)
        except (TypeError, ValueError):
            return False
        return True

    @staticmethod
    def _normalize_excerpt_id(excerpt_id: str) -> str:
        if not isinstance(excerpt_id, str):
            raise TypeError("excerpt_id must be text")
        normalized = excerpt_id.strip()
        if not normalized:
            raise ValueError("excerpt_id must be non-empty")
        return normalized

    def _record_excerpt_lookup_audit(
        self,
        excerpt: dict[str, object],
        *,
        lookup_entrypoint: str,
        lookup_resolution: str,
    ) -> None:
        """Record the lookup identity and admission evidence without excerpt content."""

        span = excerpt.get("span")
        if not isinstance(span, dict):
            span = None
        source_record = excerpt.get("doc_source_record")
        self._audit.record(
            name="excerpt_lookup_completed",
            metadata={
                "schema_version": 1,
                "excerpt_id": excerpt.get("excerpt_id"),
                "doc_id": excerpt.get("doc_id"),
                "doc_version": source_record.get("doc_version") if isinstance(source_record, dict) else None,
                "doc_type": excerpt.get("doc_type"),
                "source_type": excerpt.get("source_type"),
                "source_strategy": excerpt.get("source_strategy"),
                "retrieval_source_strategy": excerpt.get("retrieval_source_strategy"),
                "lookup_entrypoint": lookup_entrypoint,
                "lookup_resolution": lookup_resolution,
                "retrieval_backend": excerpt.get("retrieval_backend"),
                "retrieval_mode": excerpt.get("retrieval_mode"),
                "retrieval_policy": copy.deepcopy(self._retrieval_policy.as_snapshot()),
                "source_hash": excerpt.get("source_hash"),
                "doc_identity_fingerprint": excerpt.get("doc_identity_fingerprint"),
                "doc_source_record_fingerprint": excerpt.get("doc_source_record_fingerprint"),
                "excerpt_text_hash": excerpt.get("excerpt_text_hash"),
                "excerpt_fingerprint": excerpt.get("excerpt_fingerprint"),
                "excerpt_lookup_fingerprint": excerpt.get("excerpt_lookup_fingerprint"),
                "basket_item_id": excerpt.get("basket_item_id"),
                "basket_item_fingerprint": excerpt.get("basket_item_fingerprint"),
                "promotion_item_fingerprint": excerpt.get("promotion_item_fingerprint"),
                "basket_promotion_source": excerpt.get("basket_promotion_source"),
                "basket_promotion_count": excerpt.get("basket_promotion_count"),
                "basket_promotion_ready": excerpt.get("basket_promotion_ready"),
                "canonical_demo_path_steps": copy.deepcopy(
                    excerpt.get("canonical_demo_path_steps", [])
                ),
                "span": copy.deepcopy(span),
            },
        )

    def _run_fts_first_retrieval(
        self,
        query: RetrievalQuery,
        *,
        run_hybrid: bool = False,
        warning: str | None = None,
        fts_only_request_prefix: str | None = None,
    ) -> RetrievalResult:
        return self._run_fts_first_retrieval_snapshot(
            query,
            run_hybrid=run_hybrid,
            warning=warning,
            fts_only_request_prefix=fts_only_request_prefix,
        ).detailed_result

    def _run_fts_first_retrieval_snapshot(
        self,
        query: RetrievalQuery,
        *,
        run_hybrid: bool = False,
        warning: str | None = None,
        fts_only_request_prefix: str | None = None,
    ) -> _RetrievalRun:
        """Run the retrieval pipeline over one view of the document metadata."""

        with self._retrieval_doc_meta_view(include_retired=not self._is_doc_scoped(query.scope)):
            return self._run_fts_first_retrieval_stages(
                query,
                run_hybrid=run_hybrid,
                warning=warning,
                fts_only_request_prefix=fts_only_request_prefix,
            )

    def _run_fts_first_retrieval_stages(
        self,
        query: RetrievalQuery,
        *,
        run_hybrid: bool = False,
        warning: str | None = None,
        fts_only_request_prefix: str | None = None,
    ) -> _RetrievalRun:
        """Run the retrieval pipeline: a keyword shortlist, then an optional semantic merge.

        The keyword (SQLite FTS) strategy always runs first and yields the
        candidate shortlist.  This method handles:
        1. Keyword-only runs (run_hybrid=False): requested by retrieve_fts or a
           keyword-only query prefix, or used when embeddings are unavailable,
           downloading or disabled.
        2. Hybrid runs (run_hybrid=True, the default mode when the local index
           is current): the semantic strategy also runs and its hits are merged
           with the keyword hits and ranked deterministically (hybrid_rank).
        3. Lifecycle filtering: Excludes logically deleted, trashed, or source-deleted
           content from appearing in normal search or context assembly.
        4. Provenance persistence: Details query/filter/ranking, source chunk,
           and durable basket-promotion links.

        Hits carry auditable excerpt provenance, and promotion records that
        fail validation are returned as rejections.
        """
        started = self._now_fn()
        query_fingerprint = self._query_fingerprint(query)
        fts_match_query_fingerprint = self._fts_match_query_fingerprint(query.query_text)
        warnings_list = [warning] if warning else []
        fallback_reason = None
        vector_strategy_status = "not_requested"
        if run_hybrid:
            retrieval_policy = HYBRID_POLICY.as_snapshot()
        else:
            retrieval_policy = retrieval_policy_snapshot()

        # Lifecycle filtering: Exclude logically deleted, trashed, or source-deleted content.
        scope_doc_id = self._doc_scope_id(query.scope)
        excluded_doc_ids = self._excluded_retrieval_doc_ids() if scope_doc_id is None else ()
        if excluded_doc_ids:
            warnings_list.append(f"lifecycle_filter: {len(excluded_doc_ids)} documents excluded")
            logger.info("Lifecycle filter excluded %d document IDs from search candidates", len(excluded_doc_ids))

        fts_shortlist_limit = _fts_shortlist_limit(query.constraints.max_results)

        date_range = query.constraints.date_range
        fts_candidate_scan_limit = _fts_candidate_scan_limit(fts_shortlist_limit, date_range=date_range)
        fts_shortlist_query = self._build_fts_shortlist_query(query, max_results=fts_shortlist_limit)
        fts_shortlist_query_fingerprint = self._query_fingerprint(fts_shortlist_query)
        scoped_exclusion: dict[str, object] = {}
        audit_lifecycle_filter = None
        if scope_doc_id is not None:
            raw_fts_shortlist: tuple[str, ...] = ()
            fts_shortlist: tuple[str, ...] = ()
            lifecycle_filter_snapshot = self._lifecycle_filter_snapshot((scope_doc_id,))
            exclusions = cast(list[dict[str, object]], lifecycle_filter_snapshot["excluded_docs"])
            scoped_exclusion = next(iter(exclusions), {})
            candidate_doc_ids = () if scoped_exclusion else (scope_doc_id,)
            candidate_source = "doc_scope"
        else:
            raw_fts_shortlist = self._candidate_docs_from_fts(
                query,
                limit=fts_shortlist_limit,
                date_range=date_range,
                scan_limit=fts_candidate_scan_limit,
                include_excluded=True,
            )
            fts_shortlist = self._candidate_docs_from_fts(
                query,
                limit=fts_shortlist_limit,
                date_range=date_range,
                scan_limit=fts_candidate_scan_limit,
                include_excluded=False,
            )
            candidate_source, candidate_doc_ids = self._candidate_docs_from_scope(query.scope, fallback=fts_shortlist)
            candidate_doc_ids = self._filter_retrievable_doc_ids(candidate_doc_ids)
            lifecycle_filter_snapshot = self._lifecycle_filter_snapshot(raw_fts_shortlist)
        audit_raw_fts_shortlist = raw_fts_shortlist
        if scope_doc_id is None and self._retired_source_bindings is not None and lifecycle_filter_snapshot["excluded_docs"]:
            # The full raw shortlist is encrypted audit evidence. Its excluded
            # identities and transitions must not flow into hits or promotions.
            audit_lifecycle_filter = lifecycle_filter_snapshot
            visible_doc_ids = cast(list[str], lifecycle_filter_snapshot["retrievable_doc_ids"])
            raw_fts_shortlist = tuple(visible_doc_ids)
            lifecycle_filter_snapshot = {
                **lifecycle_filter_snapshot,
                "input_doc_ids": visible_doc_ids,
                "excluded_docs": [],
                "excluded_doc_ids": [],
                "excluded_doc_count": 0,
            }
        if date_range is not None:
            candidate_doc_ids = self._filter_candidate_doc_ids_by_date_range(candidate_doc_ids, date_range)
        if candidate_doc_ids:
            fts_run = self._fts.retrieve(query, candidate_doc_ids=candidate_doc_ids)
        else:
            fts_run = StrategyRun(strategy_id=self._fts.id, hits=[], elapsed_ms=0, cache_used=False)
        if run_hybrid and not scoped_exclusion:
            started_vec = self._now_fn()
            # The keyword strategy applies the query's document-type filter in
            # SQL.  A vector strategy is given candidate documents only, and a
            # candidate set that was not derived from the keyword shortlist
            # holds documents of every type, so the filter is applied here to
            # the candidates the vector strategy may answer for.
            vector_candidate_doc_ids = self._filter_candidate_doc_ids_by_doc_types(
                candidate_doc_ids,
                query.constraints.doc_types,
            )
            try:
                if getattr(self.vector_strategy, "checks_availability_on_search", False) is not True:
                    available, check_warning = self._check_embeddings_available()
                    if not available:
                        raise RetrievalStrategyUnavailableError(check_warning or "embeddings unavailable")
                raw_vector_hits = self._run_vector_hits(query, candidate_doc_ids=vector_candidate_doc_ids)
                vector_hits = self._filter_vector_hits_to_candidates(
                    raw_vector_hits,
                    candidate_doc_ids=vector_candidate_doc_ids,
                )
                vector_candidate_filter_snapshot = self._vector_candidate_filter_snapshot(
                    raw_vector_hits,
                    accepted_hits=vector_hits,
                    candidate_doc_ids=vector_candidate_doc_ids,
                )
                vector_strategy_status = "completed" if vector_hits else "completed_empty"
                logger.info(
                    "Hybrid vector strategy query finished with status: %s (%d raw, %d filtered hits)",
                    vector_strategy_status,
                    len(raw_vector_hits),
                    len(vector_hits),
                )
            except Exception as e:
                vector_hits = []
                vector_candidate_filter_snapshot = self._vector_candidate_filter_snapshot(
                    [],
                    accepted_hits=[],
                    candidate_doc_ids=vector_candidate_doc_ids,
                )
                vector_strategy_status = "failed"
                fallback_reason = f"embeddings query failed: {_strategy_failure_detail(e)}"
                logger.warning("Vector retrieval strategy failed: %s", fallback_reason)
                warnings_list.append(fallback_reason)
            elapsed_ms_vec = max(0, int((self._now_fn() - started_vec).total_seconds() * 1000))
            vector_run = StrategyRun(strategy_id="vector", hits=vector_hits, elapsed_ms=elapsed_ms_vec, cache_used=False)
            strategy_runs = [fts_run, vector_run]
            # Vector hits from outside the candidate set stay in the run only so
            # the lifecycle suppression record can count them; they are never
            # ranked, even if their document is restored before the merge's
            # own lifecycle read.
            ranking_runs = [
                fts_run,
                replace(
                    vector_run,
                    hits=self._vector_hits_inside_candidates(
                        vector_hits,
                        candidate_doc_ids=vector_candidate_doc_ids,
                    ),
                ),
            ]
        else:
            strategy_runs = [fts_run]
            ranking_runs = strategy_runs
            vector_candidate_filter_snapshot = self._vector_candidate_filter_snapshot(
                [],
                accepted_hits=[],
                candidate_doc_ids=candidate_doc_ids,
            )
        audit_lifecycle_suppression = self._lifecycle_suppression_snapshot(strategy_runs)
        audit_vector_candidate_filter = vector_candidate_filter_snapshot
        audit_strategy_runs = strategy_runs
        audit_vector_strategy_status = vector_strategy_status
        audit_fallback_reason = fallback_reason
        lifecycle_suppression_snapshot = audit_lifecycle_suppression
        merged_hits = self._merge_hits(
            ranking_runs,
            max_results=query.constraints.max_results,
            prefer_exact_matches=query.constraints.prefer_exact_matches,
        )
        if scope_doc_id is not None and not scoped_exclusion:
            fresh_filter = self._lifecycle_filter_snapshot((scope_doc_id,), metadata=self._verified_doc_meta())
            exclusions = cast(list[dict[str, object]], fresh_filter["excluded_docs"])
            suppressed = cast(list[dict[str, object]], audit_lifecycle_suppression["suppressed_docs"])
            scoped_exclusion = next(iter(exclusions), {}) or next(
                (item for item in suppressed if item["doc_id"] == scope_doc_id), {}
            )
        if scoped_exclusion:
            # This projection also covers a scope withheld while the search was running.
            # Evidence from those strategy runs remains available in encrypted audit.
            lifecycle_filter_snapshot = {
                **lifecycle_filter_snapshot,
                "contract_version": 1,
                "retrievable_doc_ids": [],
                "excluded_doc_count": 1,
                "excluded_docs": [{"doc_id": scope_doc_id, "reason": "source_not_retrievable"}],
                "excluded_doc_ids": [scope_doc_id],
            }
            candidate_doc_ids = ()
            merged_hits = []
            lifecycle_suppression_snapshot = self._lifecycle_suppression_snapshot([])
            vector_candidate_filter_snapshot = self._vector_candidate_filter_snapshot(
                [], accepted_hits=[], candidate_doc_ids=(),
            )
            fts_run = StrategyRun(strategy_id=self._fts.id, hits=[], elapsed_ms=0, cache_used=False)
            strategy_runs = [fts_run]
            if run_hybrid:
                vector_run = StrategyRun(strategy_id="vector", hits=[], elapsed_ms=0, cache_used=False)
                strategy_runs.append(vector_run)
            vector_strategy_status = "not_requested"
            fallback_reason = None
            warnings_list = [warning] if warning else []
        if run_hybrid and vector_strategy_status == "failed":
            retrieval_resolution = "hybrid_fts_fallback"
        elif run_hybrid and vector_strategy_status in {"completed_empty", "not_requested"}:
            retrieval_resolution = "hybrid_no_vector_hits"
        elif run_hybrid:
            retrieval_resolution = "hybrid"
        else:
            retrieval_resolution = "fts_only"
        effective_candidate_doc_count = self._effective_candidate_doc_count(candidate_doc_ids)
        candidate_resolution = self._candidate_resolution_snapshot(
            query,
            query_fingerprint=query_fingerprint,
            resolution_source=candidate_source,
            candidate_doc_ids=candidate_doc_ids,
            fts_shortlist_doc_ids=fts_shortlist,
            raw_fts_shortlist_doc_ids=raw_fts_shortlist,
            lifecycle_filter=lifecycle_filter_snapshot,
        )
        candidate_evidence = CandidateEvidenceRef(
            candidate_resolution_fingerprint=_fp.stable_fingerprint(candidate_resolution),
            lifecycle_filter_fingerprint=cast(str, candidate_resolution["lifecycle_filter_fingerprint"]),
        )
        merged_hits = self._with_run_provenance(
            merged_hits,
            query=query,
            query_fingerprint=query_fingerprint,
            fts_match_query_fingerprint=fts_match_query_fingerprint,
            retrieval_policy=retrieval_policy,
            candidate_doc_count=effective_candidate_doc_count,
            candidate_evidence=candidate_evidence,
            retrieval_resolution=retrieval_resolution,
            vector_strategy_status=vector_strategy_status,
            fallback_reason=fallback_reason,
        )
        doc_hits, merged_hits = self._build_doc_hits(
            query,
            merged_hits,
            query_fingerprint=query_fingerprint,
            retrieval_policy=retrieval_policy,
            candidate_doc_count=effective_candidate_doc_count,
            candidate_evidence=candidate_evidence,
        )
        missing_required_citations = query.constraints.require_citations and not any(
            hit.excerpt_id is not None for hit in merged_hits
        )
        if missing_required_citations and not scoped_exclusion:
            raise ValueError("citation-required retrieval returned no excerpt hits")
        retrieval_manifest = self._build_retrieval_manifest(
            doc_hits,
            merged_hits,
            retrieval_policy=retrieval_policy,
            fts_match_query_fingerprint=fts_match_query_fingerprint,
            lifecycle_filter=lifecycle_filter_snapshot,
        )
        result_fingerprint = self._build_result_fingerprint(
            query_fingerprint=query_fingerprint,
            retrieval_manifest=retrieval_manifest,
        )
        doc_hits = self._with_result_fingerprint(doc_hits, result_fingerprint=result_fingerprint)
        merged_hits = self._with_result_fingerprint(merged_hits, result_fingerprint=result_fingerprint)
        caches_used = {
            fts_run.strategy_id: fts_run.cache_used,
            **({"vector": vector_run.cache_used} if run_hybrid else {}),
        }
        retrieval_evidence = self._build_retrieval_evidence(
            query=query,
            doc_hits=doc_hits,
            hits=merged_hits,
            retrieval_manifest=retrieval_manifest,
            query_fingerprint=query_fingerprint,
            result_fingerprint=result_fingerprint,
            retrieval_policy=retrieval_policy,
            caches_used=caches_used,
            candidate_doc_count=effective_candidate_doc_count,
            candidate_resolution=candidate_resolution,
            fts_shortlist_doc_ids=fts_shortlist,
            fts_match_query_fingerprint=fts_match_query_fingerprint,
            fts_shortlist_query_fingerprint=fts_shortlist_query_fingerprint,
        )
        retrieval_manifest = self._manifest_with_basket_item_fingerprints(
            retrieval_manifest,
            cast(list[str], retrieval_evidence["basket_item_fingerprints"]),
        )
        strategy_run_summary = self._strategy_run_summary(
            strategy_runs,
            final_hits=merged_hits,
            lifecycle_suppression=lifecycle_suppression_snapshot,
            vector_strategy_status=vector_strategy_status,
        )
        audit_strategy_run_summary = self._strategy_run_summary(
            audit_strategy_runs,
            final_hits=merged_hits,
            lifecycle_suppression=audit_lifecycle_suppression,
            vector_strategy_status=audit_vector_strategy_status,
        ) if scoped_exclusion else strategy_run_summary
        active_strategy_ids = cast(list[str], retrieval_policy["active_strategy_ids"])
        audit_caches_used = {run.strategy_id: run.cache_used for run in audit_strategy_runs}
        audit_candidate_resolution = dict(candidate_resolution)
        audit_candidate_resolution.pop("lifecycle_filter")
        if audit_lifecycle_filter is not None:
            audit_candidate_resolution.update(
                raw_fts_shortlist_doc_ids=list(audit_raw_fts_shortlist),
                raw_fts_shortlist_count=len(audit_raw_fts_shortlist),
                lifecycle_filter_fingerprint=_fp.stable_fingerprint(audit_lifecycle_filter),
            )
        else:
            audit_lifecycle_filter = lifecycle_filter_snapshot
        audit_lifecycle_filter_fingerprint = audit_candidate_resolution.pop("lifecycle_filter_fingerprint")
        elapsed_ms_total = 0 if scoped_exclusion else max(0, int((self._now_fn() - started).total_seconds() * 1000))
        lifecycle_excluded_doc_ids = list(lifecycle_filter_snapshot.get("excluded_doc_ids", []))
        lifecycle_excluded_doc_count = int(lifecycle_filter_snapshot.get("excluded_doc_count", 0))
        lifecycle_suppressed_hit_doc_ids = list(lifecycle_suppression_snapshot.get("suppressed_doc_ids", []))
        lifecycle_suppressed_hit_count = int(lifecycle_suppression_snapshot.get("suppressed_hit_count", 0))
        lifecycle_suppression_fingerprint = _fp.stable_fingerprint(lifecycle_suppression_snapshot)
        vector_candidate_filter_fingerprint = _fp.stable_fingerprint(vector_candidate_filter_snapshot)
        diagnostics = {
            "retrieval_policy": retrieval_policy,
            "retrieval_backend": retrieval_policy["retrieval_backend"],
            "retrieval_mode": retrieval_policy["retrieval_mode"],
            "retrieval_resolution": retrieval_resolution,
            "vector_strategy_status": vector_strategy_status,
            "fallback_reason": fallback_reason,
            "active_strategy_ids": list(active_strategy_ids),
            "deferred_strategy_ids": list(retrieval_policy["deferred_strategy_ids"]),
            "query_fingerprint": query_fingerprint,
            "fts_match_query_fingerprint": fts_match_query_fingerprint,
            "query_scope": query.scope,
            "query_intent": query.intent,
            "doc_scope_id": self._doc_scope_id(query.scope),
            "date_range": _date_range_list(date_range),
            "fts_shortlist_limit": fts_shortlist_limit,
            "fts_shortlist_query_fingerprint": fts_shortlist_query_fingerprint,
            "fts_candidate_scan_limit": fts_candidate_scan_limit,
            "candidate_doc_count": effective_candidate_doc_count,
            "candidate_doc_ids": list(candidate_doc_ids),
            "candidate_resolution": candidate_resolution,
            "lifecycle_filter": lifecycle_filter_snapshot,
            **candidate_evidence.to_dict(),
            "lifecycle_excluded_doc_count": lifecycle_excluded_doc_count,
            "lifecycle_excluded_doc_ids": lifecycle_excluded_doc_ids,
            "lifecycle_suppression": lifecycle_suppression_snapshot,
            "lifecycle_suppression_fingerprint": lifecycle_suppression_fingerprint,
            "lifecycle_suppressed_hit_count": lifecycle_suppressed_hit_count,
            "lifecycle_suppressed_hit_doc_ids": lifecycle_suppressed_hit_doc_ids,
            "vector_candidate_filter": vector_candidate_filter_snapshot,
            "vector_candidate_filter_fingerprint": vector_candidate_filter_fingerprint,
            "fts_shortlist_count": len(fts_shortlist),
            "fts_shortlist_doc_ids": list(fts_shortlist),
            "raw_fts_shortlist_doc_ids": list(raw_fts_shortlist),
            "raw_fts_shortlist_count": len(raw_fts_shortlist),
            "strategies_used": completed_strategy_ids(active_strategy_ids, strategy_run_summary),
            "strategy_run_summary": strategy_run_summary,
            "elapsed_ms_by_strategy": {
                fts_run.strategy_id: fts_run.elapsed_ms,
                **({"vector": vector_run.elapsed_ms} if run_hybrid else {})
            },
            "caches_used": caches_used,
            "elapsed_ms_total": elapsed_ms_total,
            "doc_hits_count": len(doc_hits),
            "excerpt_hits_count": len(merged_hits),
            "doc_hits_fingerprint": retrieval_manifest["doc_hits_fingerprint"],
            "excerpt_hits_fingerprint": retrieval_manifest["excerpt_hits_fingerprint"],
            "citation_status": copy.copy(retrieval_evidence["citation_status"]),
            "query_constraints": _query_constraints_snapshot(query),
            "retrieval_evidence_fingerprint": retrieval_evidence["retrieval_evidence_fingerprint"],
            "retrieval_manifest": retrieval_manifest,
            "retrieval_evidence": retrieval_evidence,
            "result_fingerprint": result_fingerprint,
            "warnings": warnings_list,
            "fts_only_request_prefix": fts_only_request_prefix,
        }
        query_hash = hashlib.sha256(query.query_text.encode("utf-8")).hexdigest()
        audit = self._audit.record(
            name="retrieval_executed",
            metadata={
                "schema_version": 2,
                "query_hash": query_hash,
                "query_fingerprint": query_fingerprint,
                "fts_match_query_fingerprint": fts_match_query_fingerprint,
                "retrieval_policy": retrieval_policy,
                "retrieval_resolution": diagnostics["retrieval_resolution"],
                "vector_strategy_status": audit_vector_strategy_status,
                "fallback_reason": audit_fallback_reason,
                "query_scope": query.scope,
                "date_range": diagnostics["date_range"],
                "strategies_used": completed_strategy_ids(active_strategy_ids, audit_strategy_run_summary),
                "strategy_run_summary": audit_strategy_run_summary,
                "hybrid_dedupe_summary": self._hybrid_dedupe_summary(merged_hits),
                "elapsed_ms_by_strategy": diagnostics["elapsed_ms_by_strategy"],
                "caches_used": audit_caches_used,
                "doc_ids_count": len({hit.doc_id for hit in merged_hits}),
                "hits_count": len(merged_hits),
                "candidate_resolution": audit_candidate_resolution,
                "lifecycle_filter": audit_lifecycle_filter,
                "lifecycle_filter_fingerprint": audit_lifecycle_filter_fingerprint,
                "lifecycle_excluded_doc_count": audit_lifecycle_filter["excluded_doc_count"],
                "lifecycle_suppression": audit_lifecycle_suppression,
                "lifecycle_suppression_fingerprint": (
                    _fp.stable_fingerprint(audit_lifecycle_suppression)
                    if scoped_exclusion else lifecycle_suppression_fingerprint
                ),
                "vector_candidate_filter": audit_vector_candidate_filter,
                "vector_candidate_filter_fingerprint": (
                    _fp.stable_fingerprint(audit_vector_candidate_filter)
                    if scoped_exclusion else vector_candidate_filter_fingerprint
                ),
                **{
                    key: scoped_exclusion[key]
                    for key in ("doc_id", "lifecycle_status", "lifecycle_transition_fingerprint", "reason")
                    if key in scoped_exclusion
                },
                "fts_shortlist_query_fingerprint": fts_shortlist_query_fingerprint,
                "warnings": diagnostics["warnings"],
                "fts_only_request_prefix": diagnostics["fts_only_request_prefix"],
                "retrieval_manifest": self._audit_retrieval_manifest(
                    retrieval_manifest,
                    audit_lifecycle_filter_fingerprint=audit_lifecycle_filter_fingerprint,
                    audit_lifecycle_excluded_doc_count=audit_lifecycle_filter["excluded_doc_count"],
                ),
                "retrieval_evidence": self._audit_retrieval_evidence(retrieval_evidence),
                "retrieval_evidence_fingerprint": retrieval_evidence["retrieval_evidence_fingerprint"],
                "doc_hits_fingerprint": retrieval_manifest["doc_hits_fingerprint"],
                "excerpt_hits_fingerprint": retrieval_manifest["excerpt_hits_fingerprint"],
                "result_fingerprint": result_fingerprint,
            },
        )
        if missing_required_citations:
            raise ValueError("citation-required retrieval returned no excerpt hits")
        return _RetrievalRun(
            query=query,
            doc_hits=doc_hits,
            hits=merged_hits,
            _diagnostics=diagnostics,
            _evidence=retrieval_evidence,
            audit_ref=audit.event_id,
            result_fingerprint=result_fingerprint,
        )

    def fetch_excerpt(self, excerpt_id: str) -> dict[str, object]:
        """Return an excerpt payload using the canonical FTS-only lookup path."""

        return self._lookup_fts_excerpt(excerpt_id, lookup_entrypoint="fetch_excerpt")

    def _run_fts_hits(self, query: RetrievalQuery, candidate_doc_ids: tuple[str, ...]) -> list[RetrievalHit]:
        match_query, query_terms = self._build_fts_match_query(query.query_text)
        fts_match_query_fingerprint = self._fts_match_query_fingerprint(query.query_text)
        query_fingerprint = self._query_fingerprint(query)
        exact_phrase = _fp.normalized_query_text(query.query_text)
        scope_doc = self._doc_scope_id(query.scope)
        if scope_doc is not None and not self._doc_meta_is_retrievable(self._retrieval_doc_meta().get(scope_doc)):
            return []
        candidate_doc_ids = self._filter_retrievable_doc_ids(candidate_doc_ids)
        effective_candidate_doc_count = self._effective_candidate_doc_count(candidate_doc_ids)
        select_exact_rank, where_sql, params = self._fts_match_filter(
            query,
            match_query=match_query,
            exact_phrase=exact_phrase,
            scope_doc=scope_doc,
            candidate_doc_ids=candidate_doc_ids,
        )
        limit = _fts_shortlist_limit(query.constraints.max_results)
        rows = self._query_ranked_fts_rows(
            "rowid, doc_id, excerpt_id, doc_type, title_hint, char_start, char_end, text",
            select_exact_rank,
            where_sql,
            params,
            limit=limit,
        )
        hits: list[RetrievalHit] = []
        for rank, row in enumerate(rows, start=1):
            doc_id = str(row["doc_id"])
            excerpt_text = str(row["text"])
            matched_terms = _fp.matched_query_terms(query_terms, excerpt_text)
            title_hint = self._title_hint(
                str(row["title_hint"] or ""), getattr(query, "confidentiality_profile", None)
            )
            provenance = self._build_fts_provenance(
                doc_id=doc_id,
                excerpt_id=str(row["excerpt_id"]),
                char_start=int(row["char_start"]),
                char_end=int(row["char_end"]),
                text=excerpt_text,
                matched_terms=matched_terms,
                rank=rank,
                fts_rank=float(row["fts_rank"]),
                query_scope=query.scope,
                query_intent=query.intent,
                query_fingerprint=query_fingerprint,
                fts_match_query_fingerprint=fts_match_query_fingerprint,
                candidate_doc_count=effective_candidate_doc_count,
                query_date_range=query.constraints.date_range,
                title_hint=title_hint,
                confidentiality_profile=query.confidentiality_profile,
            )
            is_exact = False
            if query.constraints.prefer_exact_matches:
                try:
                    raw_rank = row["exact_rank"]
                    if raw_rank is not None:
                        is_exact = int(raw_rank) == 0
                except (IndexError, KeyError, TypeError, ValueError) as exc:
                    logger.debug("Failed to evaluate exact_rank for a hit: %s", type(exc).__name__)
                    is_exact = False
                if not is_exact and exact_phrase and excerpt_text and exact_phrase in excerpt_text.casefold():
                    is_exact = True
            if is_exact:
                provenance["exact_term_match"] = True
                provenance["exact_match"] = True

            span_dict: dict[str, object] = {
                "char_range": {"start": int(row["char_start"]), "end": int(row["char_end"])},
            }
            sec_id = provenance.get("section_id")
            if isinstance(sec_id, str) and sec_id.strip():
                span_dict["section_id"] = sec_id.strip()
            page_num = provenance.get("page_number")
            if isinstance(page_num, int) and page_num > 0:
                span_dict["page_number"] = page_num
                span_dict["page"] = page_num
            reading_order = provenance.get("reading_order")
            if isinstance(reading_order, int) and not isinstance(reading_order, bool):
                span_dict["reading_order"] = reading_order

            node_path = None
            if isinstance(sec_id, str) and sec_id.strip():
                node_path = [{"id": sec_id.strip(), "title": title_hint or sec_id.strip()}]

            hits.append(
                RetrievalHit(
                    doc_id=doc_id,
                    excerpt_id=str(row["excerpt_id"]),
                    excerpt_text=excerpt_text,
                    span=span_dict,
                    title_hint=title_hint,
                    score=_reciprocal_rank_score(rank),
                    source_strategy=_FTS_SOURCE_STRATEGY,
                    rationale="sqlite_fts_match",
                    node_path=node_path,
                    provenance=provenance,
                )
            )
        return hits


    def _filter_vector_hits_to_candidates(
        self,
        hits: list[RetrievalHit],
        *,
        candidate_doc_ids: tuple[str, ...],
    ) -> list[RetrievalHit]:
        """Keep vector results inside the candidate set, plus those whose document is not retrievable.

        Hits for documents outside the candidate set are dropped unless the
        document is not retrievable; those pass through so that the lifecycle
        suppression step can account for them.  The pipeline ranks only the
        hits inside the candidate set (_vector_hits_inside_candidates).
        """

        allowed_doc_ids = {self._normalize_and_validate_doc_id(doc_id) for doc_id in candidate_doc_ids}
        if not allowed_doc_ids:
            return []
        filtered: list[RetrievalHit] = []
        # One fresh read, taken after the vector strategy answered and only
        # when a hit falls outside the candidates, decides every such hit.
        fresh_meta: dict[str, dict[str, object]] | None = None
        for hit in hits:
            try:
                doc_id = self._normalize_and_validate_doc_id(hit.doc_id)
            except (TypeError, ValueError):
                continue
            if doc_id in allowed_doc_ids:
                filtered.append(hit)
                continue
            if fresh_meta is None:
                fresh_meta = self._verified_doc_meta()
            if not self._doc_meta_is_retrievable(fresh_meta.get(doc_id)):
                filtered.append(hit)
        return filtered

    def _vector_hits_inside_candidates(
        self,
        hits: list[RetrievalHit],
        *,
        candidate_doc_ids: tuple[str, ...],
    ) -> list[RetrievalHit]:
        """Keep the vector hits whose document is in the candidate set."""

        allowed_doc_ids = {self._normalize_and_validate_doc_id(doc_id) for doc_id in candidate_doc_ids}
        inside: list[RetrievalHit] = []
        for hit in hits:
            try:
                doc_id = self._normalize_and_validate_doc_id(hit.doc_id)
            except (TypeError, ValueError):
                continue
            if doc_id in allowed_doc_ids:
                inside.append(hit)
        return inside

    def _vector_candidate_filter_snapshot(
        self,
        raw_hits: list[RetrievalHit],
        *,
        accepted_hits: list[RetrievalHit],
        candidate_doc_ids: tuple[str, ...],
    ) -> dict[str, object]:
        canonical_candidate_doc_ids = sorted(
            {self._normalize_and_validate_doc_id(doc_id) for doc_id in candidate_doc_ids}
        )
        allowed_doc_ids = set(canonical_candidate_doc_ids)

        def canonical_hit_doc_id(hit: RetrievalHit) -> str:
            """Keep vector-filter evidence aligned with merged-hit identity.

            A vector strategy can return a valid document ID with surrounding
            whitespace.  Ranking normalizes that value later, so this audit-facing
            snapshot must do the same or equivalent retrievals receive different
            provenance fingerprints.
            """

            try:
                return self._normalize_and_validate_doc_id(hit.doc_id)
            except (TypeError, ValueError):
                return str(hit.doc_id)

        candidate_accepted_hits: list[RetrievalHit] = []
        lifecycle_passthrough_hits_by_lifecycle: dict[
            tuple[str, str, str, str | None, str], dict[str, object]
        ] = {}
        accepted_keys: set[tuple[str, str | None, str]] = set()
        lifecycle_passthrough_hit_keys: set[tuple[str, str | None, str]] = set()
        fresh_meta = self._verified_doc_meta() if accepted_hits else {}
        for hit in accepted_hits:
            hit_key = (canonical_hit_doc_id(hit), hit.excerpt_id, hit.source_strategy)
            try:
                doc_id = self._normalize_and_validate_doc_id(hit.doc_id)
            except (TypeError, ValueError):
                continue
            # Candidate membership is a snapshot taken before the vector query.
            # Re-read lifecycle state before labeling the vector result accepted:
            # a document may be trashed or logically deleted between those two
            # operations.  The raw hit remains in the strategy run so the later
            # lifecycle-suppression audit can account for it, but this candidate
            # filter must not claim that it was eligible for ranking.  Keep
            # both the eligibility decision and its audit evidence bound to
            # this one metadata read: a lifecycle update between two reads
            # would make provenance describe a different transition than the
            # one that suppressed this vector hit.
            doc_meta = fresh_meta.get(doc_id)
            lifecycle_status = (
                "missing" if doc_meta is None else self._doc_lifecycle_status(doc_meta)
            )
            if doc_meta is None or lifecycle_status in _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES:
                lifecycle_transition_fingerprint = (
                    doc_meta.get("lifecycle_transition_fingerprint")
                    if doc_meta is not None
                    and isinstance(doc_meta.get("lifecycle_transition_fingerprint"), str)
                    else None
                )
                lifecycle_key = (
                    doc_id,
                    hit.source_strategy,
                    lifecycle_status,
                    lifecycle_transition_fingerprint,
                    "lifecycle_suppression_passthrough",
                )
                lifecycle_passthrough_hit_keys.add(hit_key)
                lifecycle_evidence = {
                    "doc_id": doc_id,
                    "excerpt_id": hit.excerpt_id,
                    "source_strategy": hit.source_strategy,
                    "lifecycle_status": lifecycle_status,
                    "lifecycle_transition_fingerprint": lifecycle_transition_fingerprint,
                    "reason": "lifecycle_suppression_passthrough",
                }
                existing_evidence = lifecycle_passthrough_hits_by_lifecycle.get(lifecycle_key)
                if existing_evidence is None or str(lifecycle_evidence["excerpt_id"]) < str(
                    existing_evidence["excerpt_id"]
                ):
                    lifecycle_passthrough_hits_by_lifecycle[lifecycle_key] = lifecycle_evidence
                continue
            if doc_id in allowed_doc_ids:
                if hit_key in accepted_keys:
                    continue
                accepted_keys.add(hit_key)
                candidate_accepted_hits.append(hit)
                continue
        lifecycle_passthrough_hits = list(lifecycle_passthrough_hits_by_lifecycle.values())
        rejected_hits: list[dict[str, object]] = []
        for hit in raw_hits:
            hit_key = (canonical_hit_doc_id(hit), hit.excerpt_id, hit.source_strategy)
            if hit_key in accepted_keys or hit_key in lifecycle_passthrough_hit_keys:
                continue
            rejected_hits.append(
                {
                    "doc_id": canonical_hit_doc_id(hit),
                    "excerpt_id": hit.excerpt_id,
                    "source_strategy": hit.source_strategy,
                    "reason": "outside_candidate_set",
                }
            )
        return {
            "mode": "candidate_constrained_vector_hits",
            # This is provenance for a candidate set, rather than an ordered
            # ranking. Canonicalize every list-valued field so vector-adapter
            # result order cannot change fingerprints or audit payloads.
            "candidate_doc_ids": canonical_candidate_doc_ids,
            "candidate_doc_count": len(canonical_candidate_doc_ids),
            "raw_hit_count": len(raw_hits),
            "accepted_hit_count": len(candidate_accepted_hits),
            "rejected_hit_count": len(rejected_hits),
            "lifecycle_passthrough_hit_count": len(lifecycle_passthrough_hits),
            "accepted_doc_ids": sorted({canonical_hit_doc_id(hit) for hit in candidate_accepted_hits}),
            "rejected_doc_ids": sorted(
                {
                    str(item["doc_id"])
                    for item in rejected_hits
                    if isinstance(item.get("doc_id"), str) and item.get("doc_id")
                }
            ),
            "lifecycle_passthrough_doc_ids": sorted(
                {
                    str(item["doc_id"])
                    for item in lifecycle_passthrough_hits
                    if isinstance(item.get("doc_id"), str) and item.get("doc_id")
                }
            ),
            "rejected_hits": sorted(
                rejected_hits,
                key=lambda item: (
                    str(item["doc_id"]),
                    str(item["excerpt_id"]),
                    str(item["source_strategy"]),
                    str(item["reason"]),
                ),
            ),
            "lifecycle_passthrough_hits": sorted(
                lifecycle_passthrough_hits,
                key=lambda item: (
                    str(item["doc_id"]),
                    str(item["excerpt_id"]),
                    str(item["source_strategy"]),
                    str(item["lifecycle_status"]),
                    str(item["lifecycle_transition_fingerprint"]),
                    str(item["reason"]),
                ),
            ),
        }

    def _lifecycle_suppression_snapshot(self, runs: list[StrategyRun]) -> dict[str, object]:
        meta = self._verified_doc_meta() if any(run.hits for run in runs) else {}
        suppressed: list[dict[str, object]] = []
        suppressed_keys: set[tuple[str, str, str | None, str, str | None, str]] = set()
        for run in runs:
            for hit in run.hits:
                if not isinstance(hit, RetrievalHit):
                    raise TypeError("retrieval hit must be a RetrievalHit")
                doc_id_value = hit.doc_id
                if doc_id_value is None:
                    continue
                try:
                    doc_id = self._normalize_and_validate_doc_id(str(doc_id_value))
                except ValueError:
                    continue
                doc_meta = meta.get(doc_id)
                lifecycle_status = "missing" if doc_meta is None else self._doc_lifecycle_status(doc_meta)
                if doc_meta is not None and lifecycle_status not in _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES:
                    continue
                lifecycle_transition_fingerprint = (
                    doc_meta.get("lifecycle_transition_fingerprint")
                    if doc_meta is not None
                    and isinstance(doc_meta.get("lifecycle_transition_fingerprint"), str)
                    else None
                )
                excerpt_id_value = hit.excerpt_id
                try:
                    excerpt_id = (
                        self._normalize_excerpt_id(excerpt_id_value)
                        if excerpt_id_value is not None
                        else None
                    )
                except (TypeError, ValueError):
                    # The excluded hit is still useful lifecycle evidence even
                    # when its strategy supplied an invalid chunk identity.
                    excerpt_id = None
                suppression_key = (
                    doc_id,
                    run.strategy_id,
                    excerpt_id,
                    lifecycle_status,
                    lifecycle_transition_fingerprint,
                    "suppressed_non_retrievable_hit",
                )
                if suppression_key in suppressed_keys:
                    continue
                suppressed_keys.add(suppression_key)
                suppressed.append(
                    {
                        "doc_id": doc_id,
                        "strategy_id": run.strategy_id,
                        # Preserve the source chunk that was suppressed. This
                        # lets lifecycle audit evidence distinguish multiple
                        # excluded chunks from the same document without
                        # exposing their content.
                        "excerpt_id": excerpt_id,
                        "lifecycle_status": lifecycle_status,
                        # A lifecycle status alone cannot identify the durable
                        # transition that made this source ineligible. Preserve
                        # its fingerprint so suppression provenance can be
                        # correlated with the lifecycle audit event without
                        # exposing document content.
                        "lifecycle_transition_fingerprint": lifecycle_transition_fingerprint,
                        "reason": "suppressed_non_retrievable_hit",
                    }
                )
        # Vector adapters may return equally valid excluded hits in an arbitrary
        # order.  Keep suppression provenance stable so it can be compared and
        # audited across identical retrieval attempts.
        suppressed.sort(
            key=lambda item: (
                str(item["doc_id"]),
                str(item["strategy_id"]),
                str(item["excerpt_id"]),
                str(item["lifecycle_status"]),
                str(item["lifecycle_transition_fingerprint"]),
                str(item["reason"]),
            )
        )
        suppressed_doc_ids = sorted({str(item["doc_id"]) for item in suppressed})
        return {
            "mode": "suppress_non_retrievable_hits",
            "suppressed_hit_count": len(suppressed),
            "suppressed_doc_ids": suppressed_doc_ids,
            "suppressed_docs": suppressed,
        }


    @staticmethod
    def _with_result_fingerprint(
        hits: list[_RankedHit],
        *,
        result_fingerprint: str,
    ) -> list[_RankedHit]:
        return [
            replace(hit, provenance={**hit.provenance, "result_fingerprint": result_fingerprint})
            for hit in hits
        ]

    def _build_doc_hits(
        self,
        query: RetrievalQuery,
        hits: list[RetrievalHit],
        *,
        query_fingerprint: str | None,
        retrieval_policy: dict[str, object],
        candidate_doc_count: int | None = None,
        candidate_evidence: CandidateEvidenceRef | None = None,
    ) -> tuple[list[RetrievalDocHit], list[RetrievalHit]]:
        """Group hits by document into document hits.

        Returns the document hits and copies of the given hits, in their
        order, whose provenance carries the document fingerprint and the
        document source record.  The given hits are not changed.
        """
        meta = self._verified_doc_meta() if hits else {}
        hits = [hit for hit in hits if self._hit_matches_current_version(hit, meta.get(hit.doc_id, {}))]
        grouped: dict[str, list[int]] = {}
        doc_order: list[str] = []
        for index, hit in enumerate(hits):
            if hit.doc_id not in grouped:
                doc_order.append(hit.doc_id)
            grouped.setdefault(hit.doc_id, []).append(index)
        enriched_hits: list[RetrievalHit] = list(hits)

        doc_hits: list[RetrievalDocHit] = []
        for doc_id in doc_order:
            doc_meta = meta.get(doc_id, {})
            doc_hit_list = [hits[index] for index in grouped[doc_id]]
            top_hit = doc_hit_list[0]
            top_source_strategy = top_hit.source_strategy
            doc_rank = len(doc_hits) + 1
            doc_type = str(doc_meta.get("doc_type", ""))
            lifecycle_status = self._doc_lifecycle_status(doc_meta)
            top_excerpt_fingerprint = str(top_hit.provenance.get("excerpt_fingerprint", ""))
            top_excerpt_lookup_fingerprint = str(top_hit.provenance.get("excerpt_lookup_fingerprint", ""))
            top_excerpt_text_hash = str(
                _provenance_text_hash(top_hit.provenance) or ""
            )
            top_basket_item_id = _basket_item_id_for_excerpt(
                source_strategy=top_hit.source_strategy,
                excerpt_id=top_hit.excerpt_id,
            )
            top_excerpt_text_length = len(top_hit.excerpt_text or "")
            source_hash = self._doc_source_hash(doc_id, doc_meta=doc_meta)
            doc_identity_fingerprint = _fp.build_doc_identity_fingerprint(
                doc_id=doc_id,
                source_hash=source_hash,
                doc_type=doc_type,
            )
            doc_fingerprint = _fp.stable_fingerprint(
                {
                    "doc_id": doc_id,
                    "source_hash": source_hash,
                    "doc_type": doc_type,
                    "top_excerpt_id": top_hit.excerpt_id,
                    "top_excerpt_fingerprint": top_excerpt_fingerprint,
                    "query_fingerprint": query_fingerprint,
                }
            )
            top_document_provenance: DocumentExcerptProvenance | None = None
            for index, hit in zip(grouped[doc_id], doc_hit_list):
                hit_doc_source_record = self._doc_source_record_from_values(
                    doc_id=doc_id,
                    doc_type=doc_type,
                    source_type=doc_type,
                    title_hint=hit.title_hint,
                    source_hash=source_hash,
                    doc_fingerprint=doc_fingerprint,
                    doc_identity_fingerprint=doc_identity_fingerprint,
                    lifecycle_status=lifecycle_status,
                    # The strategy that found this excerpt, which the
                    # promotion check recomputes from the hit itself.
                    source_strategy=hit.source_strategy,
                    retrieval_source_strategy=hit.source_strategy,
                    retrieval_backend=str(retrieval_policy["retrieval_backend"]),
                    retrieval_mode=cast(str, retrieval_policy["retrieval_mode"]),
                    doc_version=_first_optional_ref_text(hit.provenance.get("doc_version"), doc_meta.get("doc_version")),
                    block_id=_first_optional_ref_text(doc_meta.get("block_id")),
                    anchor_id=_first_optional_ref_text(doc_meta.get("anchor_id")),
                    chunk_id=_first_optional_ref_text(doc_meta.get("chunk_id")),
                    model_run_id=_first_optional_ref_text(hit.provenance.get("model_run_id"), doc_meta.get("model_run_id")),
                    accepted_model_run_id=_first_optional_ref_text(
                        hit.provenance.get("accepted_model_run_id"), doc_meta.get("accepted_model_run_id")
                    ),
                )
                document_provenance = DocumentExcerptProvenance(
                    doc_fingerprint=doc_fingerprint,
                    doc_source_record=hit_doc_source_record,
                )
                if top_document_provenance is None:
                    top_document_provenance = document_provenance
                enriched_hits[index] = replace(
                    hit,
                    provenance={**hit.provenance, **document_provenance.to_dict()},
                )
            assert top_document_provenance is not None
            doc_hits.append(
                RetrievalDocHit(
                    doc_id=doc_id,
                    title_hint=top_hit.title_hint,
                    source_hash=source_hash,
                    top_excerpt_id=top_hit.excerpt_id,
                    top_score=top_hit.score,
                    source_strategy=top_source_strategy,
                    excerpt_count=len(doc_hit_list),
                    provenance=DocHitProvenance(
                        doc_id=doc_id,
                        source_hash=source_hash,
                        doc_type=doc_type,
                        lifecycle_status=lifecycle_status,
                        lifecycle_updated_at=doc_meta.get("lifecycle_updated_at"),
                        lifecycle_transition_fingerprint=doc_meta.get("lifecycle_transition_fingerprint"),
                        lifecycle_transition_source_hash=doc_meta.get("lifecycle_transition_source_hash"),
                        lifecycle_previous_status=doc_meta.get("lifecycle_previous_status"),
                        query_fingerprint=query_fingerprint,
                        fts_match_query_fingerprint=top_hit.provenance.get("fts_match_query_fingerprint"),
                        excerpt_ids=tuple(hit.excerpt_id for hit in doc_hit_list if hit.excerpt_id is not None),
                        top_excerpt_id=top_hit.excerpt_id,
                        top_basket_item_id=top_basket_item_id,
                        top_excerpt_hash=top_hit.provenance.get("hash"),
                        top_excerpt_text_hash=top_excerpt_text_hash,
                        top_excerpt_text_length=top_excerpt_text_length,
                        top_excerpt_fingerprint=top_excerpt_fingerprint,
                        top_excerpt_lookup_fingerprint=top_excerpt_lookup_fingerprint,
                        top_excerpt_span=top_hit.provenance.get("span"),
                        top_matched_terms=top_hit.provenance.get("matched_terms"),
                        top_match_count=top_hit.provenance.get("match_count"),
                        top_excerpt_rank=top_hit.provenance.get("rank"),
                        top_source_strategy=top_source_strategy,
                        top_fts_rank=top_hit.provenance.get("fts_rank"),
                        top_strategy_score=top_hit.provenance.get("strategy_score"),
                        retrieval_backend=top_hit.provenance.get(
                            "retrieval_backend",
                            cast(str, retrieval_policy["retrieval_backend"]),
                        ),
                        retrieval_policy=retrieval_policy,
                        doc_rank=doc_rank,
                        doc_identity_fingerprint=doc_identity_fingerprint,
                        doc_fingerprint=doc_fingerprint,
                        doc_source_record=top_document_provenance.doc_source_record,
                        excerpt_count=len(doc_hit_list),
                        retrieval_mode=cast(str, retrieval_policy["retrieval_mode"]),
                        query_scope=query.scope,
                        query_intent=query.intent,
                        query_date_range=query.constraints.date_range,
                        candidate_doc_count=candidate_doc_count,
                        candidate_evidence=candidate_evidence,
                    ).to_dict(),
                )
            )
        return doc_hits, enriched_hits

    def _build_retrieval_manifest(
        self,
        doc_hits: list[RetrievalDocHit],
        hits: list[RetrievalHit],
        *,
        retrieval_policy: dict[str, object],
        fts_match_query_fingerprint: str,
        lifecycle_filter: dict[str, object] | None = None,
    ) -> dict[str, object]:
        documents = [
            (hit, DocumentFingerprintClaims.read(hit.provenance)) for hit in doc_hits
        ]
        excerpts = [
            (hit, ExcerptFingerprintClaims.read(hit.provenance))
            for hit in hits
            if hit.excerpt_id is not None
        ]
        fingerprint_lists = _hit_fingerprint_lists(
            [claims for _, claims in documents],
            [claims for _, claims in excerpts],
        )
        basket_item_ids = _basket_item_ids_from_hits(hits)
        doc_hits_fingerprint = _fp.stable_fingerprint(
            [
                {
                    "doc_id": doc_hit.doc_id,
                    "doc_fingerprint": claims.doc_fingerprint,
                    "doc_identity_fingerprint": claims.doc_identity_fingerprint,
                    "doc_source_record_fingerprint": claims.doc_source_record_fingerprint,
                    "doc_rank": claims.doc_rank,
                    "excerpt_count": doc_hit.excerpt_count,
                    "source_strategy": doc_hit.source_strategy,
                    "top_basket_item_id": claims.top_basket_item_id,
                    "top_excerpt_fingerprint": claims.top_excerpt_fingerprint,
                    "top_excerpt_lookup_fingerprint": claims.top_excerpt_lookup_fingerprint,
                    "top_excerpt_id": doc_hit.top_excerpt_id,
                }
                for doc_hit, claims in documents
            ]
        )
        excerpt_hits_fingerprint = _fp.stable_fingerprint(
            [
                {
                    "doc_id": hit.doc_id,
                    "excerpt_fingerprint": claims.excerpt_fingerprint,
                    "excerpt_id": hit.excerpt_id,
                    "excerpt_text_hash": claims.excerpt_text_hash,
                    "rank": claims.rank,
                    "score": hit.score,
                    "source_strategy": hit.source_strategy,
                }
                for hit, claims in excerpts
            ]
        )
        manifest = {
            "canonical_demo_path_steps": list(RETRIEVAL_DEMO_PATH_STEPS),
            "doc_ids": [doc_hit.doc_id for doc_hit in doc_hits],
            "doc_fingerprints": fingerprint_lists["doc_fingerprints"],
            "doc_identity_fingerprints": fingerprint_lists["doc_identity_fingerprints"],
            "doc_source_record_fingerprints": fingerprint_lists["doc_source_record_fingerprints"],
            "top_excerpt_ids": [doc_hit.top_excerpt_id for doc_hit in doc_hits],
            "top_basket_item_ids": fingerprint_lists["top_basket_item_ids"],
            "top_excerpt_fingerprints": fingerprint_lists["top_excerpt_fingerprints"],
            "top_excerpt_lookup_fingerprints": fingerprint_lists["top_excerpt_lookup_fingerprints"],
            "top_excerpt_text_hashes": fingerprint_lists["top_excerpt_text_hashes"],
            "excerpt_ids": [hit.excerpt_id for hit in hits if hit.excerpt_id is not None],
            "excerpt_fingerprints": fingerprint_lists["excerpt_fingerprints"],
            "excerpt_lookup_fingerprints": fingerprint_lists["excerpt_lookup_fingerprints"],
            "excerpt_text_hashes": fingerprint_lists["excerpt_text_hashes"],
            "basket_item_ids": basket_item_ids,
            "fts_match_query_fingerprint": fts_match_query_fingerprint,
            "doc_hits_fingerprint": doc_hits_fingerprint,
            "excerpt_hits_fingerprint": excerpt_hits_fingerprint,
            "retrieval_policy": dict(retrieval_policy),
            "active_strategy_ids": list(cast(list[str], retrieval_policy["active_strategy_ids"])),
            "deferred_strategy_ids": list(cast(list[str], retrieval_policy["deferred_strategy_ids"])),
        }
        if lifecycle_filter is not None:
            manifest["lifecycle_filter"] = lifecycle_filter
            manifest["lifecycle_filter_fingerprint"] = _fp.stable_fingerprint(lifecycle_filter)
            manifest["lifecycle_excluded_doc_count"] = int(lifecycle_filter.get("excluded_doc_count", 0))
            manifest["lifecycle_excluded_doc_ids"] = list(lifecycle_filter.get("excluded_doc_ids", []))
        return manifest

    @staticmethod
    def _manifest_with_basket_item_fingerprints(
        manifest: dict[str, object],
        basket_item_fingerprints: list[str],
    ) -> dict[str, object]:
        """Return the manifest with the promotion items' basket fingerprints added.

        The result fingerprint covers the manifest without them: each
        promotion item carries the result fingerprint, so its own fingerprint
        can only be known after it.  The evidence and the result both store
        this completed form.
        """
        return {**manifest, "basket_item_fingerprints": list(basket_item_fingerprints)}

    # Version 2 keeps the evidence fingerprint and shared search facts at event
    # level. The manifest carries the ordered lookup and basket fingerprints.
    # Full citations and promotion items are available in the explicit bundles.
    _AUDIT_EVIDENCE_OMITTED_KEYS = frozenset(
        {
            "doc_citations", "excerpt_citations", "basket_promotion_items",
            "retrieval_manifest", "candidate_resolution", "fts_shortlist_doc_ids",
            "query_fingerprint", "fts_match_query_fingerprint", "fts_shortlist_query_fingerprint",
            "query_scope", "result_fingerprint", "retrieval_evidence_fingerprint",
            "retrieval_policy", "retrieval_backend", "retrieval_mode", "active_strategy_ids", "deferred_strategy_ids",
            "caches_used", "doc_hits_fingerprint", "excerpt_hits_fingerprint",
            "excerpt_lookup_fingerprints", "basket_item_fingerprints",
        }
    )

    @classmethod
    def _audit_retrieval_evidence(cls, evidence: dict[str, object]) -> dict[str, object]:
        return {key: value for key, value in evidence.items() if key not in cls._AUDIT_EVIDENCE_OMITTED_KEYS}

    @staticmethod
    def _audit_retrieval_manifest(
        manifest: dict[str, object], *,
        audit_lifecycle_filter_fingerprint: object, audit_lifecycle_excluded_doc_count: object,
    ) -> dict[str, object]:
        # Lifecycle records and shared search facts are already at event level.
        omitted = {
            "lifecycle_filter", "lifecycle_excluded_doc_ids",
            "fts_match_query_fingerprint", "retrieval_policy", "active_strategy_ids",
            "deferred_strategy_ids", "doc_hits_fingerprint", "excerpt_hits_fingerprint",
        }
        # The caller-visible manifest can omit lifecycle evidence retained in audit.
        if manifest.get("lifecycle_filter_fingerprint") == audit_lifecycle_filter_fingerprint:
            omitted.add("lifecycle_filter_fingerprint")
        if manifest.get("lifecycle_excluded_doc_count") == audit_lifecycle_excluded_doc_count:
            omitted.add("lifecycle_excluded_doc_count")
        return {
            key: value for key, value in manifest.items()
            if key not in omitted
        }

    def _build_retrieval_evidence(
        self,
        *,
        query: RetrievalQuery,
        doc_hits: list[RetrievalDocHit],
        hits: list[RetrievalHit],
        retrieval_manifest: dict[str, object],
        query_fingerprint: str,
        result_fingerprint: str,
        retrieval_policy: dict[str, object],
        caches_used: dict[str, bool],
        candidate_doc_count: int | None = None,
        candidate_resolution: dict[str, object] | None = None,
        fts_shortlist_doc_ids: tuple[str, ...] = (),
        fts_match_query_fingerprint: str,
        fts_shortlist_query_fingerprint: str,
    ) -> dict[str, object]:
        """Build the retrieval evidence from values the pipeline already computed.

        The evidence covers its promotion items. The caller-facing items also
        carry the resulting evidence fingerprint.
        """
        doc_citations: list[dict[str, object]] = []
        documents, excerpts = read_live_citations(doc_hits, hits, strict=query.constraints.require_citations)
        citation_status = _citation_status(
            query.constraints.require_citations,
            doc_count=len(documents),
            excerpt_count=len(excerpts),
        )
        for doc_hit, claims in documents:
            doc_citations.append(
                {
                    "doc_id": doc_hit.doc_id,
                    "doc_type": claims.doc_type,
                    "source_type": _source_type_from_provenance(doc_hit.provenance),
                    "title_hint": doc_hit.title_hint,
                    "source_hash": doc_hit.source_hash,
                    "doc_fingerprint": doc_hit.provenance.get("doc_fingerprint"),
                    "doc_identity_fingerprint": doc_hit.provenance.get("doc_identity_fingerprint"),
                    "query_fingerprint": query_fingerprint,
                    "fts_match_query_fingerprint": fts_match_query_fingerprint,
                    "result_fingerprint": result_fingerprint,
                    "doc_rank": doc_hit.provenance.get("doc_rank"),
                    "top_excerpt_id": doc_hit.top_excerpt_id,
                    "top_basket_item_id": doc_hit.provenance.get("top_basket_item_id"),
                    "top_excerpt_fingerprint": doc_hit.provenance.get("top_excerpt_fingerprint"),
                    "top_excerpt_lookup_fingerprint": doc_hit.provenance.get("top_excerpt_lookup_fingerprint"),
                    "top_excerpt_text_hash": doc_hit.provenance.get("top_excerpt_text_hash"),
                    "top_excerpt_span": doc_hit.provenance.get("top_excerpt_span"),
                    "top_matched_terms": doc_hit.provenance.get("top_matched_terms"),
                    "top_match_count": doc_hit.provenance.get("top_match_count"),
                    "top_fts_match_query_fingerprint": doc_hit.provenance.get("top_fts_match_query_fingerprint"),
                    "excerpt_ids": list(doc_hit.provenance.get("excerpt_ids", [])),
                    "excerpt_count": doc_hit.excerpt_count,
                    "matched_terms": doc_hit.provenance.get("top_matched_terms"),
                    "retrieval_backend": doc_hit.provenance.get("retrieval_backend"),
                    "retrieval_mode": doc_hit.provenance.get("retrieval_mode"),
                    "source_strategy": doc_hit.provenance.get("source_strategy"),
                    "retrieval_source_strategy": doc_hit.provenance.get(
                        "retrieval_source_strategy",
                        doc_hit.provenance.get("source_strategy"),
                    ),
                }
            )
        doc_rank_by_id = {
            doc_hit.doc_id: doc_hit.provenance.get("doc_rank")
            for doc_hit in doc_hits
        }

        excerpt_citations: list[dict[str, object]] = []
        for hit, claims in excerpts:
            excerpt_citations.append(
                {
                    "doc_id": hit.doc_id,
                    "excerpt_id": hit.excerpt_id,
                    "basket_item_id": _basket_item_id_for_excerpt(
                        source_strategy=claims.strategy or hit.source_strategy,
                        excerpt_id=hit.excerpt_id,
                    ),
                    "doc_type": claims.doc_type,
                    "source_type": _source_type_from_provenance(hit.provenance),
                    "title_hint": hit.title_hint,
                    "source_hash": hit.provenance.get("source_hash"),
                    "doc_identity_fingerprint": hit.provenance.get("doc_identity_fingerprint"),
                    "excerpt_text": hit.excerpt_text,
                    "snippet": _first_text_as_stored(hit.provenance.get("snippet"), hit.excerpt_text),
                    "excerpt_fingerprint": hit.provenance.get("excerpt_fingerprint"),
                    "excerpt_lookup_fingerprint": hit.provenance.get("excerpt_lookup_fingerprint"),
                    "excerpt_text_hash": claims.digest,
                    "query_fingerprint": query_fingerprint,
                    "fts_match_query_fingerprint": hit.provenance.get("fts_match_query_fingerprint"),
                    "result_fingerprint": result_fingerprint,
                    "doc_rank": doc_rank_by_id.get(hit.doc_id),
                    "span": hit.provenance.get("span"),
                    "matched_terms": hit.provenance.get("matched_terms"),
                    "match_count": hit.provenance.get("match_count"),
                    "rank": claims.final_rank if hit.provenance.get("rank") is not None else None,
                    "fts_rank": hit.provenance.get("fts_rank"),
                    "source_strategy": hit.provenance.get("source_strategy"),
                    "retrieval_source_strategy": hit.provenance.get(
                        "retrieval_source_strategy",
                        hit.provenance.get("source_strategy"),
                    ),
                    "retrieval_backend": hit.provenance.get("retrieval_backend"),
                    "retrieval_mode": hit.provenance.get("retrieval_mode"),
                }
            )

        retrieval_resolution = _first_optional_text(
            *(hit.provenance.get("retrieval_resolution") for hit in hits)
        )
        basket_promotion_items = _promotion._build_evidence_promotion_items(
            query=query,
            doc_hits=doc_hits,
            hits=hits,
            diagnostics={
                "query_fingerprint": query_fingerprint,
                "fts_match_query_fingerprint": fts_match_query_fingerprint,
                "retrieval_resolution": retrieval_resolution,
                "lifecycle_filter_fingerprint": retrieval_manifest.get("lifecycle_filter_fingerprint"),
            },
            citation_status=citation_status,
            result_fingerprint=result_fingerprint,
        )
        basket_promotion_count = len(basket_promotion_items)

        query_constraints = _query_constraints_snapshot(query)
        basket_item_fingerprints = [
            str(item["basket_item_fingerprint"])
            for item in basket_promotion_items
        ]
        manifest_snapshot = self._manifest_with_basket_item_fingerprints(
            retrieval_manifest, basket_item_fingerprints
        )
        evidence = {
            "query_fingerprint": query_fingerprint,
            "fts_match_query_fingerprint": fts_match_query_fingerprint,
            "result_fingerprint": result_fingerprint,
            "query_scope": query.scope,
            "query_intent": query.intent,
            "query_constraints": query_constraints,
            "query_constraints_fingerprint": _fp.stable_fingerprint(query_constraints),
            "fts_shortlist_query_fingerprint": fts_shortlist_query_fingerprint,
            "query_date_range": _date_range_list(query.constraints.date_range),
            "candidate_doc_count": candidate_doc_count,
            "candidate_resolution": candidate_resolution,
            "fts_shortlist_doc_ids": list(fts_shortlist_doc_ids),
            "retrieval_policy": dict(retrieval_policy),
            "retrieval_backend": cast(str, retrieval_policy["retrieval_backend"]),
            "retrieval_mode": cast(str, retrieval_policy["retrieval_mode"]),
            "active_strategy_ids": list(cast(list[str], retrieval_policy["active_strategy_ids"])),
            "deferred_strategy_ids": list(cast(list[str], retrieval_policy["deferred_strategy_ids"])),
            "caches_used": dict(caches_used),
            "doc_hits_fingerprint": retrieval_manifest.get("doc_hits_fingerprint"),
            "excerpt_hits_fingerprint": retrieval_manifest.get("excerpt_hits_fingerprint"),
            "excerpt_lookup_fingerprints": list(retrieval_manifest.get("excerpt_lookup_fingerprints", [])),
            "citation_status": dict(citation_status),
            "doc_count": len(doc_hits),
            "excerpt_count": len(hits),
            "doc_citations": doc_citations,
            "excerpt_citations": excerpt_citations,
            "basket_promotion_items": basket_promotion_items,
            "basket_promotion_count": basket_promotion_count,
            "basket_promotion_ready": basket_promotion_count > 0,
            "basket_item_ids": _basket_item_ids_from_items(basket_promotion_items),
            "basket_item_fingerprints": basket_item_fingerprints,
            "retrieval_manifest": manifest_snapshot,
        }
        evidence["retrieval_evidence_fingerprint"] = _fp.stable_fingerprint(evidence)
        return evidence


    @staticmethod
    def _build_result_fingerprint(
        *,
        query_fingerprint: str,
        retrieval_manifest: dict[str, object],
    ) -> str:
        payload = {
            "query_fingerprint": query_fingerprint,
            "fts_match_query_fingerprint": retrieval_manifest.get("fts_match_query_fingerprint"),
            "retrieval_policy": retrieval_manifest.get("retrieval_policy", {}),
            "doc_fingerprints": retrieval_manifest.get("doc_fingerprints", []),
            "top_basket_item_ids": retrieval_manifest.get("top_basket_item_ids", []),
            "top_excerpt_fingerprints": retrieval_manifest.get("top_excerpt_fingerprints", []),
            "top_excerpt_lookup_fingerprints": retrieval_manifest.get("top_excerpt_lookup_fingerprints", []),
            "excerpt_fingerprints": retrieval_manifest.get("excerpt_fingerprints", []),
            "excerpt_lookup_fingerprints": retrieval_manifest.get("excerpt_lookup_fingerprints", []),
            "top_excerpt_text_hashes": retrieval_manifest.get("top_excerpt_text_hashes", []),
            "excerpt_text_hashes": retrieval_manifest.get("excerpt_text_hashes", []),
            "basket_item_ids": retrieval_manifest.get("basket_item_ids", []),
            "active_strategy_ids": retrieval_manifest.get("active_strategy_ids", []),
            "deferred_strategy_ids": retrieval_manifest.get("deferred_strategy_ids", []),
        }
        return _fp.stable_fingerprint(payload)


    def _candidate_docs_from_fts(
        self,
        query: RetrievalQuery,
        *,
        limit: int,
        date_range: tuple[str, str] | None = None,
        scan_limit: int | None = None,
        include_excluded: bool = False,
    ) -> tuple[str, ...]:
        effective_scan_limit = scan_limit if scan_limit is not None else _fts_candidate_scan_limit(
            limit,
            date_range=date_range,
        )
        doc_ids: list[str] = []
        seen: set[str] = set()
        # Documents withheld beyond the cache's lifecycle record are left out
        # in SQL once known, as lifecycle exclusions are, so they take no row
        # of the scan and no slot of the shortlist.
        withheld_known: set[str] = set()
        cleared: set[str] = set()
        batch_limit = max(_FTS_MIN_SHORTLIST_ROWS, min(max(limit, 1), effective_scan_limit))
        while True:
            rows = self._query_fts_candidate_rows(
                query,
                limit=batch_limit,
                include_excluded=include_excluded,
                **({"withheld_doc_ids": tuple(sorted(withheld_known))} if withheld_known else {}),
            )
            # Lifecycle and date checks for a batch share one metadata read.
            batch_meta = (
                self._retrieval_doc_meta()
                if rows and (not include_excluded or date_range is not None)
                else {}
            )
            batch_doc_ids: list[str] = []
            for row in rows:
                # Candidate rows are written by add_or_update_document with a
                # normalized id; normalize again so a row that does not hold
                # one is normalized, or refused, before it is ranked.
                # Deduplicating before lifecycle checks keeps the shortlist and
                # its provenance document-based even when equivalent IDs differ
                # in whitespace.
                try:
                    raw_doc_id = row["doc_id"]
                except (KeyError, TypeError) as exc:
                    raise ValueError("FTS candidate row is missing doc_id") from exc
                if not isinstance(raw_doc_id, str):
                    raise ValueError("FTS candidate row doc_id must be a string")
                doc_id = self._normalize_and_validate_doc_id(raw_doc_id)
                if doc_id in seen:
                    continue
                seen.add(doc_id)
                doc_meta = batch_meta.get(doc_id)
                if not include_excluded and not self._doc_meta_is_retrievable(doc_meta):
                    continue
                if date_range is not None and not self._doc_meta_matches_date_range(doc_meta, date_range):
                    continue
                batch_doc_ids.append(doc_id)
            # One question per batch, about documents not already answered for.
            unanswered = tuple(doc_id for doc_id in batch_doc_ids if doc_id not in cleared)
            newly_withheld = (
                set(self._withheld_from_retrieval(unanswered)) & set(unanswered)
                if unanswered and not include_excluded
                else set()
            )
            cleared.update(doc_id for doc_id in unanswered if doc_id not in newly_withheld)
            for doc_id in batch_doc_ids:
                if doc_id in newly_withheld:
                    continue
                doc_ids.append(doc_id)
                if len(doc_ids) >= limit:
                    return tuple(doc_ids)
            if newly_withheld:
                # Scan the same number of rows again without them.  The known
                # set grows on every pass, so this ends.
                withheld_known.update(newly_withheld)
                continue
            if len(rows) < batch_limit or batch_limit >= effective_scan_limit:
                break
            next_batch_limit = min(effective_scan_limit, max(batch_limit + 1, batch_limit * 2))
            if next_batch_limit == batch_limit:
                break
            batch_limit = next_batch_limit
        return tuple(doc_ids)

    def _query_fts_candidate_rows(
        self,
        query: RetrievalQuery,
        *,
        limit: int,
        include_excluded: bool = False,
        withheld_doc_ids: tuple[str, ...] = (),
    ) -> list[sqlite3.Row]:
        match_query, _query_terms = self._build_fts_match_query(query.query_text)
        exact_phrase = _fp.normalized_query_text(query.query_text)
        select_exact_rank, where_sql, params = self._fts_match_filter(
            query,
            match_query=match_query,
            exact_phrase=exact_phrase,
            scope_doc=self._doc_scope_id(query.scope),
            include_excluded=include_excluded,
            withheld_doc_ids=withheld_doc_ids,
        )
        return self._query_ranked_fts_rows(
            "doc_id, char_start",
            select_exact_rank,
            where_sql,
            params,
            limit=max(1, limit),
        )

    def _query_ranked_fts_rows(
        self,
        columns: str,
        select_exact_rank: str,
        where_sql: str,
        params: list[object],
        *,
        limit: int,
    ) -> list[sqlite3.Row]:
        """Run the common keyword ranking query with a caller-owned projection."""
        sql = (
            f"SELECT {columns}, bm25(fts_entries) AS fts_rank, {select_exact_rank} "
            "FROM fts_entries "
            f"WHERE {where_sql} "
            "ORDER BY exact_rank ASC, fts_rank ASC, doc_id ASC, char_start ASC, char_end ASC, excerpt_id ASC "
            "LIMIT ?"
        )
        return self._query_fts_db(sql, (*params, limit))

    def _fts_match_filter(
        self,
        query: RetrievalQuery,
        *,
        match_query: str,
        exact_phrase: str,
        scope_doc: str | None,
        candidate_doc_ids: tuple[str, ...] = (),
        include_excluded: bool = False,
        withheld_doc_ids: tuple[str, ...] = (),
    ) -> tuple[str, str, list[object]]:
        """Build the exact-rank column, WHERE clause and parameters of a keyword query.

        Shared by the keyword hit query and the shortlist candidate query, so
        both filter by the same rule: the MATCH expression, the excluded
        documents (unless ``include_excluded``), the document scope or else the
        candidate documents, and the document types.  ``withheld_doc_ids`` are
        left out as excluded documents are; only the shortlist passes them.  The exact rank is
        computed only when exact matches are preferred; otherwise the column is
        a constant that nothing reads.  The caller appends its LIMIT parameter.
        """

        if query.constraints.prefer_exact_matches:
            select_exact_rank = (
                f"CASE WHEN instr({_SQL_CASEFOLD_FUNCTION}(text), ?) > 0 THEN 0 ELSE 1 END AS exact_rank"
            )
        else:
            select_exact_rank = "0 AS exact_rank"
        binding_filter = self._fts_source_binding_filter(include_retired=include_excluded)
        where_clauses = [f"fts_entries MATCH ?{binding_filter}"]
        params: list[object] = []
        if query.constraints.prefer_exact_matches:
            params.append(exact_phrase)
        params.append(match_query)
        excluded_doc_ids = self._excluded_retrieval_doc_ids()
        if excluded_doc_ids and not include_excluded:
            where_clauses.append(f"doc_id NOT IN {_SQL_DOC_ID_LIST}")
            params.append(_sql_doc_id_list(excluded_doc_ids))
        if withheld_doc_ids:
            where_clauses.append(f"doc_id NOT IN {_SQL_DOC_ID_LIST}")
            params.append(_sql_doc_id_list(withheld_doc_ids))
        if scope_doc is not None:
            where_clauses.append("doc_id = ?")
            params.append(scope_doc)
        elif candidate_doc_ids:
            where_clauses.append(f"doc_id IN {_SQL_DOC_ID_LIST}")
            params.append(_sql_doc_id_list(candidate_doc_ids))
        allowed_doc_types = _canonicalize_doc_types(query.constraints.doc_types)
        if allowed_doc_types:
            placeholders = ",".join("?" for _ in allowed_doc_types)
            where_clauses.append(f"lower(doc_type) IN ({placeholders})")
            params.extend(allowed_doc_types)
        return select_exact_rank, " AND ".join(where_clauses), params

    @staticmethod
    def _build_fts_shortlist_query(query: RetrievalQuery, *, max_results: int) -> RetrievalQuery:
        """Preserve search-shaping constraints when deriving the shortlist query.

        The shortlist should stay aligned with the caller's intent so exact-match
        preferences and other query-shaping flags can influence the candidate
        document set before the final FTS retrieval pass.
        """

        # Built field by field rather than with dataclasses.replace: callers
        # may pass a query object that only provides these attributes.
        return RetrievalQuery(
            query_text=query.query_text,
            scope=query.scope,
            intent=query.intent,
            constraints=RetrievalConstraints(
                max_results=max_results,
                doc_types=query.constraints.doc_types,
                date_range=query.constraints.date_range,
                require_citations=query.constraints.require_citations,
                section_hint=query.constraints.section_hint,
                prefer_exact_matches=query.constraints.prefer_exact_matches,
            ),
            confidentiality_profile=query.confidentiality_profile,
        )


    def _candidate_docs_from_scope(self, scope: str, *, fallback: tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
        """Return the source and the documents a search may draw from.

        A document scope names one document, which the query alone chose, so
        what the authority withholds is left out of it here.  Otherwise the
        candidates are the keyword shortlist ``fallback``, which already left
        out what the authority withholds (_candidate_docs_from_fts).
        With a document authority and an attached semantic index they are
        every active document the authority holds whose label the cache can
        hold: a keyword shortlist cannot discover a purely semantic match.
        The lifecycle, date and type filters still apply downstream.
        """
        scope_doc_id = self._doc_scope_id(scope)
        authority = self.document_authority
        if scope_doc_id is not None:
            candidates = (self._normalize_and_validate_doc_id(scope_doc_id),)
            withheld = self._withheld_from_retrieval(candidates)
            return "doc_scope", tuple(doc_id for doc_id in candidates if doc_id not in withheld)
        if authority is not None and self.vector_strategy is not None and self.vector_strategy.index_attached():
            return "document_authority", tuple(
                label for label in authority.active_labels() if self._label_is_representable(label)
            )
        return "fts_shortlist", self._canonical_candidate_doc_ids(fallback)

    def _canonical_candidate_doc_ids(self, candidate_doc_ids: tuple[str, ...]) -> tuple[str, ...]:
        """Validate and stably deduplicate candidate documents for retrieval evidence.

        FTS shortlist rows can contain the same document more than once when a
        document has multiple matching chunks.  Candidate provenance describes
        documents, rather than chunks, so duplicate IDs must not inflate the
        candidate count or lifecycle exclusion evidence.
        """

        unique_doc_ids: list[str] = []
        seen_doc_ids: set[str] = set()
        for doc_id in candidate_doc_ids:
            normalized_doc_id = self._normalize_and_validate_doc_id(doc_id)
            if normalized_doc_id in seen_doc_ids:
                continue
            seen_doc_ids.add(normalized_doc_id)
            unique_doc_ids.append(normalized_doc_id)
        return tuple(unique_doc_ids)

    def _candidate_resolution_snapshot(
        self,
        query: RetrievalQuery,
        *,
        query_fingerprint: str,
        resolution_source: str,
        candidate_doc_ids: tuple[str, ...],
        fts_shortlist_doc_ids: tuple[str, ...],
        raw_fts_shortlist_doc_ids: tuple[str, ...],
        lifecycle_filter: dict[str, object],
    ) -> dict[str, object]:
        # Keep provenance trustworthy even for direct/internal callers that
        # provide an unnormalized shortlist. Candidate evidence is counted by
        # document, not by the number of matching FTS chunks.
        candidate_doc_ids = self._canonical_candidate_doc_ids(candidate_doc_ids)
        fts_shortlist_doc_ids = self._canonical_candidate_doc_ids(fts_shortlist_doc_ids)
        raw_fts_shortlist_doc_ids = self._canonical_candidate_doc_ids(raw_fts_shortlist_doc_ids)
        query_filters = {
            **_query_constraints_snapshot(query),
            "confidentiality_profile": query.confidentiality_profile,
        }
        return {
            "scope": query.scope,
            "query_scope": query.scope,
            "query_intent": query.intent,
            "query_fingerprint": query_fingerprint,
            "resolution_source": resolution_source,
            "query_filters": query_filters,
            "candidate_doc_ids": list(candidate_doc_ids),
            "candidate_doc_count": len(candidate_doc_ids),
            "fts_shortlist_doc_ids": list(fts_shortlist_doc_ids),
            "fts_shortlist_count": len(fts_shortlist_doc_ids),
            "raw_fts_shortlist_doc_ids": list(raw_fts_shortlist_doc_ids),
            "raw_fts_shortlist_count": len(raw_fts_shortlist_doc_ids),
            "lifecycle_filter": lifecycle_filter,
            "lifecycle_filter_fingerprint": _fp.stable_fingerprint(lifecycle_filter),
        }

    def _lifecycle_filter_snapshot(
        self,
        candidate_doc_ids: tuple[str, ...],
        *,
        metadata: dict[str, dict[str, object]] | None = None,
    ) -> dict[str, object]:
        meta = self._retrieval_doc_meta() if metadata is None else metadata
        retrievable_doc_ids: list[str] = []
        excluded_docs: list[dict[str, object]] = []
        validated_input_doc_ids: list[str] = []
        canonical_doc_ids = self._canonical_candidate_doc_ids(candidate_doc_ids)
        allowed_by_cache = tuple(
            doc_id for doc_id in canonical_doc_ids
            if self._doc_meta_is_retrievable(meta.get(doc_id)) and "_retired_source_binding" not in meta[doc_id]
        )
        withheld = self._withheld_from_retrieval(allowed_by_cache) if allowed_by_cache else set()
        for norm_doc_id in canonical_doc_ids:
            validated_input_doc_ids.append(norm_doc_id)
            doc_meta = meta.get(norm_doc_id)
            if doc_meta is None:
                excluded_docs.append(
                    {
                        "doc_id": norm_doc_id,
                        "lifecycle_status": "missing",
                        "lifecycle_transition_fingerprint": None,
                        "reason": "missing_doc_metadata",
                    }
                )
                continue
            lifecycle_status = self._doc_lifecycle_status(doc_meta)
            if lifecycle_status in _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES:
                excluded_docs.append(
                    {
                        "doc_id": norm_doc_id,
                        "lifecycle_status": lifecycle_status,
                        # Keep lifecycle suppression evidence tied to the
                        # exact durable transition that hid this document.
                        # The status alone is insufficient once a source has
                        # been trashed, restored, and trashed again.
                        "lifecycle_transition_fingerprint": (
                            doc_meta.get("lifecycle_transition_fingerprint")
                            if isinstance(doc_meta.get("lifecycle_transition_fingerprint"), str)
                            else None
                        ),
                        "reason": "excluded_lifecycle_status",
                    }
                )
                continue
            if norm_doc_id in withheld or "_retired_source_binding" in doc_meta:
                # The cache still calls it current; the canonical store does not
                # hold it as an active document, so it is not retrievable.
                excluded_docs.append(
                    {
                        "doc_id": norm_doc_id,
                        "lifecycle_status": lifecycle_status,
                        "lifecycle_transition_fingerprint": None,
                        "reason": "source_not_retrievable",
                    }
                )
                continue
            retrievable_doc_ids.append(norm_doc_id)
        return {
            "mode": "exclude_deleted_lifecycle",
            "input_doc_ids": validated_input_doc_ids,
            "retrievable_doc_ids": retrievable_doc_ids,
            "excluded_doc_count": len(excluded_docs),
            "excluded_docs": excluded_docs,
            "excluded_doc_ids": [str(item["doc_id"]) for item in excluded_docs],
        }

    def _filter_candidate_doc_ids_by_date_range(
        self,
        candidate_doc_ids: tuple[str, ...],
        date_range: tuple[str, str],
    ) -> tuple[str, ...]:
        if not candidate_doc_ids:
            return ()
        canonical_doc_ids = self._canonical_candidate_doc_ids(candidate_doc_ids)
        # One metadata read serves the whole pass.  Reading it again for each
        # candidate decrypts and parses the complete file once per document,
        # and a project-wide search passes every document through here.
        meta = self._retrieval_doc_meta()
        return tuple(
            doc_id
            for doc_id in canonical_doc_ids
            if self._doc_meta_matches_date_range(meta.get(doc_id), date_range)
        )

    def _filter_candidate_doc_ids_by_doc_types(
        self,
        candidate_doc_ids: tuple[str, ...],
        doc_types: tuple[str, ...],
    ) -> tuple[str, ...]:
        """Keep the candidates whose indexed type the query's type filter allows."""

        allowed_doc_types = set(_canonicalize_doc_types(doc_types))
        if not allowed_doc_types or not candidate_doc_ids:
            return candidate_doc_ids
        canonical_doc_ids = self._canonical_candidate_doc_ids(candidate_doc_ids)
        meta = self._retrieval_doc_meta()
        return tuple(
            doc_id
            for doc_id in canonical_doc_ids
            if str(meta.get(doc_id, {}).get("doc_type", "")).casefold() in allowed_doc_types
        )

    def _filter_retrievable_doc_ids(self, candidate_doc_ids: tuple[str, ...]) -> tuple[str, ...]:
        if not candidate_doc_ids:
            return ()
        canonical_doc_ids = self._canonical_candidate_doc_ids(candidate_doc_ids)
        # See _filter_candidate_doc_ids_by_date_range: one read for the pass.
        # Merged hits are checked again against a fresh read (_merge_hits).
        meta = self._retrieval_doc_meta()
        return tuple(
            doc_id
            for doc_id in canonical_doc_ids
            if self._doc_meta_is_retrievable(meta.get(doc_id))
        )

    def _excluded_retrieval_doc_ids(self) -> tuple[str, ...]:
        meta = self._retrieval_doc_meta()
        return tuple(
            sorted(
                doc_id
                for doc_id, doc_meta in meta.items()
                if self._doc_lifecycle_status(doc_meta) in _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES
            )
        )

    def _doc_is_retrievable(self, doc_id: str) -> bool:
        return self._doc_meta_is_retrievable(self._verified_doc_meta().get(doc_id))

    @staticmethod
    def _doc_meta_is_retrievable(doc_meta: dict[str, object] | None) -> bool:
        if doc_meta is None:
            return False
        return (
            RetrievalService._doc_lifecycle_status(doc_meta)
            not in _RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES
        )

    def _hit_matches_current_version(self, hit: RetrievalHit, metadata: Mapping[str, object]) -> bool:
        return not self._require_keyword_binding or (
            hit.provenance.get("doc_version") == metadata.get("doc_version")
            and ("source_binding" in metadata or (
                hit.source_strategy == "vector" and metadata.get("_canonical_source_only") is True
            ))
        )

    @staticmethod
    def _doc_lifecycle_status(doc_meta: dict[str, object]) -> str:
        if "lifecycle_status" not in doc_meta:
            return _DEFAULT_DOC_LIFECYCLE_STATUS
        status = doc_meta["lifecycle_status"]
        if status is None:
            return _DEFAULT_DOC_LIFECYCLE_STATUS
        try:
            return _normalize_lifecycle_status(status)
        except (ValueError, TypeError):
            # The status is consulted for every candidate and every hit, so one
            # bad entry would otherwise log on each lookup; the stored value is
            # metadata and stays out of the log.
            if not _INVALID_LIFECYCLE_STATUS_LOGGED.is_set():
                _INVALID_LIFECYCLE_STATUS_LOGGED.set()
                logger.warning(
                    "Unsupported document lifecycle status of type %s in metadata; "
                    "treating as 'logically_deleted' for safety (later occurrences are not logged)",
                    type(status).__name__,
                )
            return "logically_deleted"

    @staticmethod
    def _effective_candidate_doc_count(candidate_doc_ids: tuple[str, ...]) -> int:
        return len(candidate_doc_ids)

    @staticmethod
    def _is_doc_scoped(scope: str) -> bool:
        return scope.startswith("doc:")

    @staticmethod
    def _doc_scope_id(scope: str) -> str | None:
        if scope.startswith("doc:"):
            return scope.split(":", 1)[1].strip()
        return None

    @staticmethod
    def _doc_meta_matches_date_range(
        doc_meta: dict[str, object] | None,
        date_range: tuple[str, str],
    ) -> bool:
        if doc_meta is None:
            return False
        updated_at = doc_meta.get("updated_at")
        if not isinstance(updated_at, str) or not updated_at:
            return False
        updated_date = RetrievalService._parse_date_value(updated_at)
        if updated_date is None:
            return False
        start_date = RetrievalService._parse_date_value(date_range[0])
        end_date = RetrievalService._parse_date_value(date_range[1])
        if start_date is None or end_date is None:
            return False
        return start_date <= updated_date <= end_date

    @staticmethod
    def _parse_date_value(value: str) -> date | None:
        try:
            return _parse_date_constraint_value(value, field_name="date")
        except ValueError:
            return None

    def _upsert_fts_entries(
        self, *, doc_id: str, doc_type: str, title_hint: str | None, text: str, source_binding: str | None,
    ) -> None:
        with self._connect_fts_db() as conn:
            conn.execute("DELETE FROM fts_entries WHERE doc_id = ?", (doc_id,))
            for start, end, segment in self._iter_fts_segments(text):
                if not segment:
                    continue
                conn.execute(
                    """
                    INSERT INTO fts_entries(
                      doc_id, excerpt_id, doc_type, title_hint, char_start, char_end, text, source_binding
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc_id,
                        self._make_fts_excerpt_id(doc_id=doc_id, char_start=start, char_end=end, text=segment),
                        doc_type,
                        title_hint,
                        start,
                        end,
                        segment,
                        source_binding,
                    ),
                )

    def _iter_fts_segments(self, text: str) -> list[tuple[int, int, str]]:
        if not text:
            return []
        step = max(1, _FTS_SEGMENT_CHARS - _FTS_SEGMENT_OVERLAP_CHARS)
        segments: list[tuple[int, int, str]] = []
        seen_ranges: set[tuple[int, int]] = set()
        for raw_start in range(0, len(text), step):
            raw_end = min(len(text), raw_start + _FTS_SEGMENT_CHARS)
            start = self._segment_start(text, raw_start)
            end = self._segment_end(text, raw_end)
            if end <= start:
                continue
            segment_range = (start, end)
            if segment_range in seen_ranges:
                continue
            seen_ranges.add(segment_range)
            segments.append((start, end, text[start:end]))
            if raw_end >= len(text):
                break
        return segments

    @staticmethod
    def _segment_start(text: str, raw_start: int) -> int:
        if raw_start <= 0:
            return 0
        scan_start = max(0, raw_start - _FTS_BOUNDARY_SCAN_CHARS)
        for index in range(raw_start, scan_start, -1):
            if text[index - 1].isspace():
                return index
        return raw_start

    @staticmethod
    def _segment_end(text: str, raw_end: int) -> int:
        if raw_end >= len(text):
            return len(text)
        scan_end = min(len(text), raw_end + _FTS_BOUNDARY_SCAN_CHARS)
        for index in range(raw_end, scan_end):
            if text[index].isspace():
                return index
        return raw_end

    @staticmethod
    def _make_fts_excerpt_id(*, doc_id: str, char_start: int, char_end: int, text: str) -> str:
        payload = f"{doc_id}:{char_start}:{char_end}:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"
        return f"fts_{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:24]}"

    def _find_fts_excerpt(self, excerpt_id: str) -> dict[str, object] | None:
        """Return the indexed excerpt as an unnormalized lookup payload, or None.

        The lookup normalizes it once, after it has checked that the
        document may be answered for.
        """
        row = self._fetch_fts_row(excerpt_id)
        if row is not None:
            doc_id = str(row["doc_id"])
            text = str(row["text"])
            text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            # A lookup has no confidentiality profile, so it always names the
            # document by the pseudonym a confidential search gives it.
            title_hint = self._title_hint(str(row["title_hint"] or ""), "confidential")
            doc_type = str(row["doc_type"])
            char_start = int(row["char_start"])
            char_end = int(row["char_end"])
            # The source hash and the provenance share one metadata read.  The
            # lookup decides whether it may answer on a fresh read of its own.
            with self._retrieval_doc_meta_view():
                source_hash = self._doc_source_hash(doc_id, doc_meta=self._retrieval_doc_meta().get(doc_id, {}))
                prov = self._build_fts_provenance(
                    doc_id=doc_id,
                    excerpt_id=excerpt_id,
                    char_start=char_start,
                    char_end=char_end,
                    text=text,
                    title_hint=title_hint,
                )
            prov_span = prov.get("span")
            return {
                "source_binding": row["source_binding"] if self._require_keyword_binding else None,
                "excerpt_id": excerpt_id,
                "doc_id": doc_id,
                "doc_type": doc_type,
                "title_hint": title_hint,
                "source_hash": source_hash,
                "source_strategy": "fts",
                "span": (
                    dict(prov_span)
                    if isinstance(prov_span, Mapping)
                    else {"char_range": {"start": char_start, "end": char_end}}
                ),
                "text": text,
                "text_hash": text_hash,
                "provenance": prov,
            }
        return None

    def _build_fts_provenance(
        self,
        *,
        doc_id: str,
        excerpt_id: str,
        char_start: int,
        char_end: int,
        text: str,
        matched_terms: tuple[str, ...] = (),
        rank: int | None = None,
        fts_rank: float | None = None,
        query_scope: str | None = None,
        query_intent: str | None = None,
        query_date_range: tuple[str, str] | None = None,
        query_fingerprint: str | None = None,
        fts_match_query_fingerprint: str | None = None,
        candidate_doc_count: int | None = None,
        title_hint: str | None = None,
        confidentiality_profile: str | None = None,
    ) -> dict[str, object]:
        meta = self._retrieval_doc_meta().get(doc_id, {})
        text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        source_hash = self._doc_source_hash(doc_id, doc_meta=meta)
        doc_type = str(meta.get("doc_type", ""))
        lifecycle_status = self._doc_lifecycle_status(meta)
        normalized_title_hint = title_hint.strip() if isinstance(title_hint, str) else None
        if normalized_title_hint == "":
            normalized_title_hint = None
        doc_identity_fingerprint = _fp.build_doc_identity_fingerprint(
            doc_id=doc_id,
            source_hash=source_hash,
            doc_type=doc_type,
        )
        refs, source_ref_scope = _excerpt_structure_refs(
            meta,
            excerpt_id=excerpt_id,
            char_start=char_start,
            char_end=char_end,
        )
        # The promotion check and the excerpt lookup recompute both excerpt
        # fingerprints over the char_range-only span; computing them here over
        # the span with section, page or reading-order keys withheld every
        # excerpt of a structured document as stale_excerpt_fingerprint.
        fingerprint_span: dict[str, object] = {"char_range": {"start": char_start, "end": char_end}}
        provenance = KeywordHitProvenance(
            doc_id=doc_id,
            source_hash=source_hash,
            doc_type=doc_type,
            lifecycle_status=lifecycle_status,
            excerpt_id=excerpt_id,
            text=text,
            text_hash=text_hash,
            span=_excerpt_structure_span(refs, char_start=char_start, char_end=char_end),
            matched_terms=tuple(matched_terms),
            rank=rank,
            fts_rank=fts_rank,
            retrieval_backend=self._retrieval_policy.retrieval_backend,
            retrieval_mode=self._retrieval_policy.retrieval_mode,
            retrieval_policy=self._retrieval_policy.as_snapshot(),
            doc_identity_fingerprint=doc_identity_fingerprint,
            excerpt_lookup_fingerprint=_fp.build_excerpt_lookup_fingerprint(
                excerpt_id=excerpt_id,
                doc_id=doc_id,
                source_hash=source_hash,
                span=fingerprint_span,
                text_hash=text_hash,
                source_strategy=KeywordHitProvenance.source_strategy,
                retrieval_backend=self._retrieval_policy.retrieval_backend,
                retrieval_mode=self._retrieval_policy.retrieval_mode,
                lookup_resolution="fts",
            ),
            excerpt_fingerprint=_fp.build_excerpt_fingerprint(
                doc_id=doc_id,
                excerpt_id=excerpt_id,
                span=fingerprint_span,
                text_hash=text_hash,
                source_hash=source_hash,
            ),
            confidentiality_profile=(
                confidentiality_profile
                if confidentiality_profile in _SUPPORTED_CONFIDENTIALITY_PROFILES
                else None
            ),
            lifecycle_transitions={
                lifecycle_key: lifecycle_value
                for lifecycle_key in _LIFECYCLE_TRANSITION_KEYS
                if isinstance(lifecycle_value := meta.get(lifecycle_key), str)
            },
            structure_refs=refs,
            source_ref_scope=source_ref_scope,
            title_hint=normalized_title_hint,
            query_scope=query_scope,
            query_intent=query_intent,
            query_date_range=query_date_range,
            query_fingerprint=query_fingerprint,
            fts_match_query_fingerprint=fts_match_query_fingerprint,
            candidate_doc_count=candidate_doc_count,
        ).to_dict()
        if self._require_keyword_binding and isinstance(meta.get("doc_version"), str):
            provenance["doc_version"] = meta["doc_version"]
        return provenance


    def _load_doc_meta(self) -> dict[str, dict[str, object]]:
        payload = self._read_encrypted_json(self._root / _DOC_META_FILE, default={})
        if not isinstance(payload, dict):
            return {}
        out: dict[str, dict[str, object]] = {}
        for key, value in payload.items():
            if isinstance(key, str) and isinstance(value, dict):
                out[key] = value
        return out

    def _verified_doc_meta(self, *, include_retired: bool = False) -> dict[str, dict[str, object]]:
        cached = self._load_doc_meta()
        if self._source_bindings is None:
            return cached
        active = self._source_bindings()
        verified = {}
        for label, entry in cached.items():
            binding = active.get(label)
            if binding == (entry.get("doc_version"), entry.get("source_binding")):
                verified[label] = entry
            elif binding is not None:
                # Semantic hits carry their own version proof. Keyword rows
                # and all cached source fields stay withheld until refreshed.
                verified[label] = {"doc_version": binding[0], "_canonical_source_only": True}
            else:
                # Retired entries record lifecycle evidence. They lack a
                # verified binding for keyword rows or active source data.
                verified[label] = {
                    key: entry[key]
                    for key in ("doc_version", "lifecycle_status", "lifecycle_transition_fingerprint")
                    if key in entry
                }
        if include_retired and self._retired_source_bindings is not None:
            # Independently verified historical bindings are usable only in
            # the raw shortlist. They never become valid current bindings.
            versions_by_label = {
                label: version for label, entry in cached.items()
                if label not in active and isinstance(entry.get("source_binding"), str)
                and isinstance(version := entry.get("doc_version"), str)
            }
            if versions_by_label:
                for label, (binding, created_at) in self._retired_source_bindings(versions_by_label).items():
                    if binding == cached[label].get("source_binding"):
                        verified[label].update(_retired_source_binding=binding, updated_at=created_at)
        return verified

    @property
    def _require_keyword_binding(self) -> bool:
        return self._source_bindings is not None

    @contextmanager
    def _retrieval_doc_meta_view(self, *, include_retired: bool = False) -> Iterator[None]:
        """Read the document metadata once for the stages of one retrieval.

        Each read decrypts and parses the whole metadata file.  The stages
        before ranking (the excluded ids, the keyword shortlist, the candidate
        filters, the lifecycle evidence and the provenance of each keyword row)
        share this one copy through ``_retrieval_doc_meta``.  The lifecycle
        checks made after the strategies have answered (the vector candidate
        filter and its evidence, the merge and the suppression evidence)
        read the file afresh once per pass, so a document trashed while a
        search runs is still withheld. An excerpt lookup holds a view only while
        it builds the excerpt's provenance, then reads afresh for the lifecycle decision.

        A view already held by this service for the current context is reused.
        """

        current = _RETRIEVAL_DOC_META_VIEW.get()
        if current is not None and current[0] is self:
            yield
            return
        token = _RETRIEVAL_DOC_META_VIEW.set((self, self._verified_doc_meta(include_retired=include_retired)))
        try:
            yield
        finally:
            _RETRIEVAL_DOC_META_VIEW.reset(token)

    def _retrieval_doc_meta(self) -> dict[str, dict[str, object]]:
        """The metadata of the retrieval in progress, or a fresh read outside one.

        Callers only read the returned mapping.
        """

        current = _RETRIEVAL_DOC_META_VIEW.get()
        if current is not None and current[0] is self:
            return current[1]
        return self._verified_doc_meta()

    def _read_doc_text(self, doc_id: str) -> str:
        """Return a document's full text from the store that holds it.

        The cache keeps no copy of a document's text, so without a document
        authority there is none to return; with one, it is the current version
        of the active document labelled ``doc_id``.
        """
        snapshot = self.document_authority.current_version(doc_id) if self.document_authority is not None else None
        if snapshot is None:
            raise KeyError("unknown doc_id")
        return snapshot["content"]

    def _normalize_and_validate_doc_id(self, doc_id: str) -> str:
        return _normalize_document_id(doc_id)

    def _doc_source_hash(self, doc_id: str, *, doc_meta: dict[str, object] | None = None) -> str:
        if doc_meta is None:
            doc_meta = self._verified_doc_meta().get(doc_id, {})
        source_hash = doc_meta.get("source_hash")
        if isinstance(source_hash, str) and source_hash:
            return source_hash
        try:
            text = self._read_doc_text(doc_id)
        except KeyError:
            return ""
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _validate_query(self, query: RetrievalQuery) -> None:
        if not query.query_text.strip():
            raise ValueError("query_text is required")
        query_terms = _fp.query_terms(query.query_text)
        if not query_terms:
            raise ValueError("query_text must contain at least one searchable term")
        if len(query_terms) > 100:
            raise ValueError("query_text cannot contain more than 100 unique searchable terms")
        if query.constraints.max_results < 1:
            raise ValueError("max_results must be greater than zero")
        if query.scope.startswith("section:"):
            raise ValueError("section scope is unsupported until FTS fallback can resolve section targets")
        if query.scope.startswith("doc:"):
            doc_scope_id = self._doc_scope_id(query.scope)
            if not doc_scope_id:
                raise ValueError("doc scope must include a document id")
            # An unknown document is not refused here: like a hidden one, it
            # leaves the scope with no retrievable candidate, so a scoped
            # search does not tell a caller whether a hidden document exists.
            self._normalize_and_validate_doc_id(doc_scope_id)
        if query.scope.startswith("collection:"):
            collection_id = query.scope.split(":", 1)[1].strip()
            if not collection_id:
                raise ValueError("collection scope must include a collection id")
            raise ValueError("collection scope is unsupported until FTS fallback can resolve collection targets")
        if query.scope not in {"vault"} and not any(query.scope.startswith(prefix) for prefix in ("collection:", "doc:")):
            raise ValueError("unsupported scope")
        if query.intent not in _SUPPORTED_RETRIEVAL_INTENTS:
            raise ValueError(f"unsupported intent: {query.intent}")
        if not is_confidentiality_profile(query.confidentiality_profile):
            raise ValueError("Retrieval query requires a canonical confidentiality profile")

    def _canonicalize_query_scope(self, query: RetrievalQuery) -> RetrievalQuery:
        scope = query.scope
        if scope.startswith("doc:"):
            doc_id = scope.split(":", 1)[1].strip()
            try:
                normalized_doc_id = self._normalize_and_validate_doc_id(doc_id)
            except (ValueError, TypeError):
                normalized_doc_id = doc_id
            canonical_scope = f"doc:{normalized_doc_id}"
        else:
            canonical_scope = scope
        if canonical_scope == query.scope:
            return query
        return replace(query, scope=canonical_scope)

    def _title_hint(self, title: str | None, confidentiality_profile: str | None) -> str | None:
        """Name a document by its title as the confidentiality profile allows.

        This is the only place a title becomes a hint, so a document carries
        one name in keyword hits, semantic hits and lookup.
        Under the confidential profile the name is ``doc:`` and ten hex digits
        of an HMAC of the stripped title, keyed from the cache key, so a
        holder of a result cannot confirm a guessed title by hashing it.
        """
        if not title:
            return None
        text = str(title).strip()
        if not text:
            return None
        if enforces_confidentiality(confidentiality_profile):
            digest = hmac.new(self._title_pseudonym_key(), text.encode("utf-8"), hashlib.sha256).hexdigest()
            return f"doc:{digest[:10]}"
        # Cutting at 80 characters can leave a trailing space, and a title hint
        # with surrounding whitespace is refused when a promotion is admitted.
        return text[:80].strip()

    def _title_pseudonym_key(self) -> bytes:
        return hmac.new(self._key, _TITLE_PSEUDONYM_KEY_LABEL, hashlib.sha256).digest()

    # The cache's lock, atomic write and keyword schema live in
    # ``retrieval.cache_storage``; where the cache is kept is the
    # cache_storage collaborator's.
    _atomic_write_bytes = _cache_storage._atomic_write_bytes
    _document_update_transaction = _cache_storage._document_update_transaction
    _initialize_fts_schema = _cache_storage._initialize_fts_schema

    def _require_open(self) -> None:
        # The key is dropped when the service is closed with its project; a
        # closed service must not read a cache as empty, nor write one.
        if self._key is None:
            raise RuntimeError("The search index was closed with its project.")

    def _read_cache_bytes(self, path: Path) -> bytes | None:
        return self.cache_storage.read_bytes(path)

    def _write_cache_bytes(self, path: Path, payload: bytes) -> None:
        self.cache_storage.write_bytes(path, payload)

    def _read_encrypted_json(self, path: Path, *, default: object) -> object:
        """The cache metadata at ``path``, or ``default`` when there is none.

        Checked first: a closed service must not read a damaged file as an
        empty cache below and then write one.  A file that does not
        authenticate or parse is refused, unless the cache storage reads it
        as an empty cache (``metadata_unreadable``).
        """
        self._require_open()
        try:
            return _cache_storage._read_encrypted_json(self, path, default=default)
        except ValueError as error:
            if not self.cache_storage.metadata_unreadable(error):
                raise
            return default

    def _write_encrypted_json(self, path: Path, payload: object) -> None:
        self._require_open()
        _cache_storage._write_encrypted_json(self, path, payload)

    @contextmanager
    def _connect_fts_db(self) -> Iterator[sqlite3.Connection]:
        """A keyword-index connection whose writes are kept when it closes without error."""
        with self.cache_storage.keyword_connection(self._initialize_fts_schema) as conn:
            yield conn

    @contextmanager
    def _read_fts_db(self) -> Iterator[sqlite3.Connection]:
        """A keyword-index connection for a query that changes nothing.

        The base storage hands out the connection writes use
        (_connect_fts_db).  The trust service's storage borrows the project
        image read-only instead, so a keyword query does not serialize and
        compare the whole image when it ends.
        """
        with self.cache_storage.keyword_read_connection(self._connect_fts_db) as conn:
            yield conn

    def _query_fts_db(self, sql: str, params: tuple[object, ...]) -> list[sqlite3.Row]:
        metadata = self._retrieval_doc_meta() if self._require_keyword_binding else {}

        def binding_matches(doc_id: str, row_binding: str | None, include_retired: int) -> bool:
            entry = metadata.get(doc_id, {})
            return row_binding is not None and (
                row_binding == entry.get("source_binding")
                or (bool(include_retired) and row_binding == entry.get("_retired_source_binding"))
            )

        with self._read_fts_db() as conn:
            conn.create_function(_SQL_CASEFOLD_FUNCTION, 1, _sql_casefold, deterministic=True)
            if self._require_keyword_binding:
                conn.create_function(_SQL_SOURCE_BINDING_FUNCTION, 3, binding_matches, deterministic=True)
            rows = conn.execute(sql, params).fetchall()
        return rows

    def _fts_source_binding_filter(self, *, include_retired: bool = False) -> str:
        if self._require_keyword_binding:
            return f" AND {_SQL_SOURCE_BINDING_FUNCTION}(doc_id, source_binding, {int(include_retired)})"
        return ""

    def _fetch_fts_row(self, excerpt_id: str) -> sqlite3.Row | None:
        rows = self._query_fts_db(
            "SELECT doc_id, excerpt_id, doc_type, title_hint, char_start, char_end, text, source_binding "
            "FROM fts_entries WHERE excerpt_id = ? LIMIT 1",
            (excerpt_id,),
        )
        return rows[0] if rows else None

    @staticmethod
    def _build_fts_match_query(query_text: str) -> tuple[str, tuple[str, ...]]:
        terms = _fp.query_terms(query_text)
        return _fp.fts_match_expression(terms), terms

    @staticmethod
    def _fts_match_query_fingerprint(query_text: str) -> str:
        return _fp.fts_match_query_fingerprint(_fp.query_terms(query_text))


# Rules the application's durable basket stores retrieval promotions under and
# checks them against when it loads them. A change to any of them makes every
# stored promotion fail validation at the next start, so they are named here as
# this module's contract with that caller instead of being reached as private
# helpers. The caller imports them lazily, inside the functions that need them,
# so importing the engine still does not import retrieval. The fingerprint and
# span rules live in the fingerprints module; these are the same functions.

stable_fingerprint = _fp.stable_fingerprint
canonicalize_span = _fp.canonicalize_span
build_excerpt_fingerprint = _fp.build_excerpt_fingerprint


def basket_item_add_kwargs_from_promotion_item(
    promotion_item: dict[str, object],
) -> dict[str, object]:
    """Validate a promotion item and return the basket-item fields it admits."""
    return _basket_item_add_kwargs_from_promotion_item(promotion_item)


# The serialized views of a result live in retrieval.bundles, which imports this
# module's names; it is imported last so those names exist whichever module is
# imported first.  Nothing here calls it any longer (the result and hit records
# import it when a view is asked for), but importing the service still loads
# it, as it did when the result was defined here.
from exegesis_engine.retrieval import bundles as _bundles  # noqa: E402,F401
