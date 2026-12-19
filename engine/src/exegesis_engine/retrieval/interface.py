from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from typing import Protocol


@dataclass(frozen=True)
class StrategyRun:
    strategy_id: str
    hits: list[Any]
    elapsed_ms: int
    cache_used: bool


class RetrievalStrategy(Protocol):
    id: str

    def supports(self, query: Any) -> bool:
        ...

    def retrieve(self, query: Any, *, candidate_doc_ids: tuple[str, ...]) -> StrategyRun:
        ...


class SemanticSearchStrategy(Protocol):
    """The semantic half of hybrid retrieval, as RetrievalService uses it.

    ``availability()`` answers whether a search can run now, with a fixed
    reason when it cannot (the reason reaches result diagnostics and
    warnings).  ``search(query, candidate_doc_ids)`` returns the nearest
    hits, in rank order, among the candidate documents; the service still
    filters every hit against its own candidates and lifecycle records.
    Either may raise: the service records the strategy as failed and answers
    with keyword hits only.

    A strategy can declare ``checks_availability_on_search = True`` when its
    search validates availability against the same snapshot it uses for hits.
    The service then leaves the final availability check to that search.
    """

    def availability(self) -> tuple[bool, str | None]:
        ...

    def search(self, query: Any, candidate_doc_ids: tuple[str, ...]) -> list[Any]:
        ...

    def index_attached(self) -> bool:
        """Whether a semantic index is attached, whether or not it is current.

        RetrievalService asks this only when it has a document authority:
        while an index is attached, an unscoped search takes every active
        document the authority holds as a candidate, because a keyword
        shortlist cannot discover a purely semantic match.
        """
        ...


class DocumentAuthority(Protocol):
    """The canonical store that holds a retrieval service's documents.

    The retrieval cache records the documents it indexed and their lifecycle
    as the application reported it.  The authority says what the store holds
    now; RetrievalService decides from these answers which documents may be
    retrieved, looked up and indexed, so the rules stay in one place.
    """

    def active_labels(self) -> Iterable[str]:
        """The label of every active document, in the store's order."""
        ...

    def has_document_record(self, doc_id: str) -> bool:
        """Whether the store keeps a document under this label or id, in any state."""
        ...

    def holds_version(self, version_id: str) -> bool:
        """Whether the store holds this document version."""
        ...

    def current_version(self, doc_id: str) -> Mapping[str, Any] | None:
        """The current version of the active document labelled ``doc_id``.

        A mapping with ``content`` and ``version_id``, and ``created_at``
        when the store recorded it; None when no active document has the
        label or the document has no version.
        """
        ...


class RetrievalCacheStorage(Protocol):
    """Where a retrieval service keeps its cache, as RetrievalService uses it.

    The cache is a metadata file, encrypted by the service under
    ``cache_key()`` for its ``artifact_owner``, and a keyword index. ``cache_key()`` is asked once,
    when the service is built.  ``read_bytes``/``write_bytes`` hold the
    ciphertext of one cache artifact (None: there is none yet).
    ``metadata_unreadable(error)`` decides what a metadata file that does not
    authenticate or parse means: False refuses it (the error is raised),
    True reads it as an empty cache.  ``keyword_connection`` yields a
    connection with the keyword table, whose writes are kept when it closes
    without error, and is given the service's schema initializer.
    ``keyword_read_connection`` yields one for a query that changes nothing;
    it is given the service's own writable connection (its
    ``_connect_fts_db``) for when the storage has no separate read path.
    """

    @property
    def artifact_owner(self) -> str:
        ...

    def cache_key(self) -> bytes:
        ...

    def read_bytes(self, path: Path) -> bytes | None:
        ...

    def write_bytes(self, path: Path, payload: bytes) -> None:
        ...

    def metadata_unreadable(self, error: ValueError) -> bool:
        ...

    def keyword_connection(
        self, initialize_schema: Callable[[sqlite3.Connection], None]
    ) -> AbstractContextManager[sqlite3.Connection]:
        ...

    def keyword_read_connection(
        self, write_connection: Callable[[], AbstractContextManager[sqlite3.Connection]]
    ) -> AbstractContextManager[sqlite3.Connection]:
        ...
