"""Retrieval rules shared by the retrieval service and the payload modules.

The service writes promotion items, doc source records and fingerprints; the
payload modules read them back.  Each value here used to be written out in both
places and kept equal by comment.  The fingerprint function the two sides
share lives in ``retrieval.fingerprints``. The profile vocabulary comes from
the dependency-free confidentiality profile module.
"""

from __future__ import annotations

from exegesis_engine.services.confidentiality_profile import (
    CONFIDENTIALITY_PROFILES as SUPPORTED_CONFIDENTIALITY_PROFILES,
)


# The backend and mode names a retrieval run records.  ``retrieval.policy``
# builds its two policies from them, and the promotion and payload-rebuild
# checks accept exactly these names.
FTS_RETRIEVAL_BACKEND = "sqlite_fts"
FTS_FIRST_RETRIEVAL_MODE = "fts_first"
HYBRID_RETRIEVAL_MODE = "hybrid"

SUPPORTED_FTS_PROMOTION_RETRIEVAL_MODES = frozenset({FTS_FIRST_RETRIEVAL_MODE, HYBRID_RETRIEVAL_MODE})

# The backend names a keyword-promotable record may carry.  Every retrieval
# path, the hybrid one included, writes the keyword backend.  A tuple, not a
# set: membership then compares by equality, so an unhashable value fails the
# check instead of raising TypeError.
FTS_PROMOTION_RETRIEVAL_BACKENDS = (FTS_RETRIEVAL_BACKEND,)

# Lifecycle statuses whose documents retrieval never returns or promotes.
RETRIEVAL_EXCLUDED_DOC_LIFECYCLE_STATUSES = frozenset(
    {
        "archived",
        "deleted",
        "hidden",
        "logically_deleted",
        "missing",
        "permanently_deleted",
        "purged",
        "source_deleted",
        "tombstoned",
        "trashed",
    }
)

# The optional, content-free reference keys a source reference (and a canonical
# doc source record) may carry.  The writer's allowed doc-source-record keys
# include exactly these, and the reader validates a record by exact key set, so
# both sides take them from here.
SOURCE_REF_KEYS = (
    "doc_version",
    "block_id",
    "anchor_id",
    "chunk_id",
    "model_run_id",
    "accepted_model_run_id",
)

FTS_SOURCE_STRATEGY = "fts"
FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE = "fts_excerpt_lookup"

# Fewest rows a keyword pass asks for, however few results the query wants.
FTS_MIN_SHORTLIST_ROWS = 25


def fts_shortlist_limit(max_results: int) -> int:
    """Row limit of every keyword pass: the shortlist and the final query.

    Recorded as ``fts_shortlist_limit`` in a run's diagnostics; the payload
    rebuild derives the same value from the stored query constraints.
    """

    return max(FTS_MIN_SHORTLIST_ROWS, max_results)


def fts_candidate_scan_limit(limit: int, *, date_range: object | None) -> int:
    """How many keyword rows the shortlist may scan to fill ``limit`` documents.

    A date range is applied after the keyword query, so the scan widens to find
    enough documents inside the range.
    """

    if date_range is None:
        return limit
    return max(limit, limit * 4, 100)


def basket_item_id_for_excerpt(*, source_strategy: object, excerpt_id: object) -> str | None:
    """The durable basket item id for an excerpt, or None when it cannot be promoted.

    Only FTS excerpts have a basket identity: ``retrieval:fts:<excerpt_id>``.
    """

    source = _optional_text(source_strategy)
    excerpt = _optional_text(excerpt_id)
    if source is None or excerpt is None:
        return None
    normalized_source = source.casefold()
    if normalized_source != FTS_SOURCE_STRATEGY:
        return None
    return f"retrieval:{normalized_source}:{excerpt}"


def _optional_text(value: object) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return None
