"""Live retrieval bridge: encrypted project FTS plus durable Nomic vectors."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from functools import cached_property
import logging
from pathlib import Path
import sqlite3
from typing import Any

from exegesis_engine.audit import AuditLog
from exegesis_engine.rag.index_status import IndexJob, summarize_index_status
from exegesis_engine.retrieval.cache_storage import _DOC_BLOBS, atomic_write_bytes
from exegesis_engine.retrieval.fingerprints import stable_fingerprint
from exegesis_engine.retrieval.provenance_records import SemanticHitProvenance
from exegesis_engine.retrieval.service import (
    RetrievalHit,
    RetrievalQuery,
    RetrievalService,
    RetrievalStrategyUnavailableError,
)
from exegesis_engine.retrieval.semantic_passages import best_passage, load_passage_cache, passage_cache_key

logger = logging.getLogger(__name__)
_INDEX_NOT_READY = "Local semantic indexing is not ready; keyword search is available."
_INDEX_NOT_CURRENT = "Local index is pending or degraded; using keyword search."


def _keyword_table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'fts_entries'"
    ).fetchone() is not None


class TrustVectorStrategy:
    """Local Nomic semantic search over the canonical project store.

    It answers whether semantic search can run (availability) and which
    documents are nearest a query (search).  The index runtime and the query
    preparer are attached by the client once the local model is ready; until
    both are, semantic search is unavailable.  The store decides which
    documents a match may name: only an active document with a label, at the
    version its embedding was made from.  ``title_hint(query, label)`` names
    the document of a hit.
    """

    checks_availability_on_search = True

    def __init__(self, project_store, *, title_hint: Callable[[RetrievalQuery, str], str | None]) -> None:
        self.project_store = project_store
        self.index_runtime = None
        self.query_preparer = None
        self._title_hint = title_hint

    def index_attached(self) -> bool:
        return self.index_runtime is not None

    def availability(self) -> tuple[bool, str | None]:
        if self.index_runtime is None or self.query_preparer is None:
            return False, _INDEX_NOT_READY
        preflight = self.index_runtime.jobs.list_retrieval_jobs(status_only=True)
        if not summarize_index_status(preflight).is_index_current:
            return False, _INDEX_NOT_CURRENT
        return True, None

    def search(self, query: RetrievalQuery, candidate_doc_ids: Iterable[str]) -> list[RetrievalHit]:
        runtime, preparer = self.index_runtime, self.query_preparer
        if runtime is None or preparer is None:
            raise RetrievalStrategyUnavailableError(_INDEX_NOT_READY)
        # Currency must describe the exact jobs used to admit semantic hits.
        # The preflight status can already be stale after keyword retrieval.
        job_snapshot = runtime.jobs.list_retrieval_jobs()
        if not summarize_index_status(job_snapshot).is_index_current:
            raise RetrievalStrategyUnavailableError(_INDEX_NOT_CURRENT)
        jobs = {job.source_id: job for job in job_snapshot}
        prepared = preparer.prepare_query(query.query_text)
        if not prepared.is_available:
            # Without a query embedding the semantic strategy did not run.  The
            # hybrid step records a strategy that raises as failed, with a
            # fallback reason and a warning; an empty answer would be recorded
            # as a semantic search that ran and matched nothing.  The message
            # is fixed because the preparer's own text can quote a local path.
            raise RetrievalStrategyUnavailableError("the local query embedding could not be prepared; keyword results only")
        candidates = set(candidate_doc_ids)
        # One listing of the store's active documents answers for the whole
        # search: each store call reads the whole encrypted image.  A match may
        # name only an active, labelled candidate with an indexing job, and the
        # index ranks only those documents, so a nearer document outside them
        # cannot take a candidate's place within the limit.
        active_labels = self._active_document_labels()
        sources = {
            source: label for source, label in active_labels.items()
            if label in candidates and source in jobs and jobs[source].document_id == source
        }
        wanted = query.constraints.max_results
        if not sources:
            return []
        # The version and passage filters still run after the nearest
        # neighbours are fetched, so a candidate edited since its embedding,
        # or one without a passage, can still leave fewer hits than asked for.
        # Ask in growing batches until enough neighbours survive or the index
        # has no more candidates to give.
        limit = max(wanted, 1)
        examined: set[str] = set()
        result = []
        while True:
            matches = runtime.vectors.search_documents(prepared.embedding, limit=limit, source_ids=sources.keys())
            fresh = [match for match in matches if match.record.source_id not in examined]
            self._collect_hits(query, fresh, jobs, sources, prepared, result)
            examined.update(match.record.source_id for match in fresh)
            if len(result) >= wanted or len(matches) < limit or limit >= len(sources):
                break
            limit = min(limit * 2, max(len(sources), limit + 1))
        return result[:wanted] if wanted > 0 else result

    def _collect_hits(
        self,
        query: RetrievalQuery,
        matches: list[Any],
        jobs: Mapping[str, IndexJob],
        sources: Mapping[str, str],
        prepared: Any,
        result: list[RetrievalHit],
    ) -> None:
        survivors = []
        for match in matches:
            source = match.record.source_id
            # The index ranks only the candidate sources; a match outside them
            # (from an index that ignores the filter) is still never returned.
            label = sources.get(source)
            if label is None:
                continue
            job = jobs[source]
            _project_id, records = self.project_store.db.get_retrieval_sources(label=label)
            if (
                not records
                or records[0]["document_id"] != source
                or records[0]["version_id"] != job.document_version_id
            ):
                continue
            survivors.append((match, job, label, records[0]["content"]))
        if not survivors:
            return
        passage_cache = load_passage_cache(self.project_store.db, (text for _match, _job, _label, text in survivors))
        for match, job, label, text in survivors:
            passage = best_passage(text, passage_cache.get(passage_cache_key(text)), prepared.embedding)
            if passage is None:
                continue
            start, end = passage
            result.append(RetrievalHit(
                doc_id=label, excerpt_id=None, excerpt_text=text[start:end], span={"char_range": {"start": start, "end": end}},
                title_hint=self._title_hint(query, label),
                score=match.score,
                source_strategy="vector", rationale="Local Nomic semantic match", node_path=None,
                provenance=SemanticHitProvenance(
                    document_version=job.document_version_id,
                    source_document_id=match.record.source_id,
                    native_rank=len(result) + 1,
                ).to_dict(),
            ))

    def _active_document_labels(self) -> dict[str, str]:
        """The label of every active document the store holds, by its immutable id.

        A document without a label has no name a search could return it under.
        """
        labels = {}
        _project_id, records = self.project_store.db.get_retrieval_sources()
        for row in records:
            source = row.get("document_id")
            label = row.get("label")
            if isinstance(source, str) and isinstance(label, str) and label.strip():
                labels[source] = label
        return labels

    def close(self) -> None:
        preparer, self.query_preparer = self.query_preparer, None
        if preparer is not None:
            preparer.close()


class CanonicalDocumentAuthority:
    """The canonical project store, answering for the documents retrieval may use.

    RetrievalService holds the rules (which documents are withheld, which a
    lookup may answer for, what an unscoped semantic search may draw from,
    what indexing reads); this only reports what the store holds.
    """

    def __init__(self, project_store) -> None:
        self.project_store = project_store

    def active_labels(self) -> Iterator[str]:
        for row in self.project_store.db.list_documents():
            yield row["document_id"]

    def has_document_record(self, doc_id: str) -> bool:
        return self.project_store.db.get_document_deletion_state(doc_id) is not None

    def holds_version(self, version_id: str) -> bool:
        return self.project_store.db.get_document_version(version_id) is not None

    def current_version(self, doc_id: str) -> Mapping[str, Any] | None:
        project_id, sources = self.project_store.db.get_retrieval_sources(label=doc_id)
        if not sources:
            return None
        source = sources[0]
        return {**source, "source_binding": self.source_binding(project_id, source)}

    def current_source_bindings(self) -> dict[str, tuple[str, str]]:
        project_id, sources = self.project_store.db.get_retrieval_sources()
        return {
            source["label"]: (source["version_id"], self.source_binding(project_id, source))
            for source in sources
        }

    def retired_source_bindings(self, versions_by_label: Mapping[str, str]) -> dict[str, tuple[str, str]]:
        project_id, sources = self.project_store.db.get_retired_retrieval_sources(versions_by_label)
        return {
            source["label"]: (self.source_binding(project_id, source), source["created_at"])
            for source in sources
        }

    @staticmethod
    def source_binding(project_id: str, source: Mapping[str, str]) -> str:
        return stable_fingerprint([project_id, source["document_id"], source["version_id"]])


class ProjectCacheStorage:
    """Where the trust service keeps its retrieval cache: with the project.

    The cache key is derived from the project's root key, through the
    store's public subkey and derived-data surfaces.  The metadata file
    is kept on disk in the cache directory, encrypted under that key; the
    keyword rows live in the project store, so the metadata file is the only
    artifact read and written here.
    """

    def __init__(self, project_store) -> None:
        self.project_store = project_store

    @cached_property
    def artifact_owner(self) -> str:
        return self.project_store.get_project_id()

    def cache_key(self) -> bytes:
        return self.project_store.db.domain_subkey("ui_retrieval_cache_v1")

    def read_bytes(self, path: Path) -> bytes | None:
        if not path.exists():
            return None
        return path.read_bytes()

    def write_bytes(self, path: Path, payload: bytes) -> None:
        atomic_write_bytes(path, payload)

    def metadata_unreadable(self, error: ValueError) -> bool:
        # The cache is derived from the project store.  A metadata file that
        # no longer authenticates (an interrupted write, a damaged file, a
        # file written under another key) reads as an empty cache: nothing
        # is retrievable until the store's active documents are indexed
        # again, which rewrites the file.  Refusing it instead would fail
        # every search, every indexing call and every lifecycle change.
        logger.warning(
            "Retrieval cache metadata could not be read (%s); treating the cache as empty",
            type(error).__name__,
        )
        return True

    @contextmanager
    def keyword_connection(
        self, initialize_schema: Callable[[sqlite3.Connection], None]
    ) -> Iterator[sqlite3.Connection]:
        # A writable borrow is one store transaction, as the store's own
        # writers use, joining an active outer transaction.
        with self.project_store.db.derived_data_connection(readonly=False) as conn:
            old_factory = conn.row_factory
            conn.row_factory = sqlite3.Row
            try:
                initialize_schema(conn)
                yield conn
            finally:
                conn.row_factory = old_factory

    @contextmanager
    def keyword_read_connection(
        self, write_connection: Callable[[], AbstractContextManager[sqlite3.Connection]]
    ) -> Iterator[sqlite3.Connection]:
        # A keyword query borrows the project image read-only: the store's
        # write transaction would serialize the whole image on exit and compare
        # it with the file, only to find nothing to publish.  Inside an active
        # store transaction the borrow joins it with writes refused.  The
        # keyword table is created by its first use; until a write has created
        # it, the query goes through the writable connection as before, which
        # creates it.
        with self.project_store.db.derived_data_connection(readonly=True) as conn:
            if _keyword_table_exists(conn):
                old_factory = conn.row_factory
                conn.row_factory = sqlite3.Row
                try:
                    yield conn
                finally:
                    conn.row_factory = old_factory
                return
        with write_connection() as conn:
            yield conn


class TrustRetrievalService(RetrievalService):
    """The retrieval service the product runs, over the encrypted canonical project store.

    It is the base service with three collaborators: semantic search is a
    TrustVectorStrategy (``index_runtime`` and ``query_preparer`` are its
    attributes), the project store is the document authority (what it no
    longer holds as active is not retrieved, and indexing reads each
    document's text from it), and the cache is kept with the project
    (ProjectCacheStorage).
    """

    def __init__(self, project_store, *, audit_log: AuditLog, downloader: object = None) -> None:
        # ``downloader`` is accepted for the application's existing calls and
        # not used: semantic readiness comes from the index runtime, and the
        # base service no longer reads the model cache.
        del downloader
        # The cache lives in its own directory, keyed only from the project's
        # key. The project store refuses a folder that still holds the older
        # .retrieval layout, and no migration reads that layout.
        authority = CanonicalDocumentAuthority(project_store)
        super().__init__(
            project_store.project_root / ".exegesis-search",
            audit_log=audit_log,
            vector_strategy=TrustVectorStrategy(project_store, title_hint=self._semantic_hit_title_hint),
            document_authority=authority,
            cache_storage=ProjectCacheStorage(project_store),
            source_bindings=authority.current_source_bindings,
            retired_source_bindings=authority.retired_source_bindings,
        )
        self.project_store = project_store
        self._remove_document_blobs()

    # The canonical store holds every document's text. Earlier versions kept a
    # second encrypted copy in the cache, which was never read on a product
    # path, was never removed, and was named by the unkeyed SHA-256 of its
    # label, so a holder of the project folder could confirm a guessed
    # document name without the passphrase. Opening a project removes them.
    def _remove_document_blobs(self) -> None:
        directory = self._root / _DOC_BLOBS
        try:
            entries = list(directory.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            return
        for entry in entries:
            if entry.name.endswith(".enc") and entry.is_file() and not entry.is_symlink():
                entry.unlink(missing_ok=True)

    @property
    def index_runtime(self) -> Any:
        return self.vector_strategy.index_runtime

    @index_runtime.setter
    def index_runtime(self, runtime: Any) -> None:
        self.vector_strategy.index_runtime = runtime

    @property
    def query_preparer(self) -> Any:
        return self.vector_strategy.query_preparer

    @query_preparer.setter
    def query_preparer(self, preparer: Any) -> None:
        self.vector_strategy.query_preparer = preparer

    def _semantic_hit_title(self, label: str) -> str:
        title = self._retrieval_doc_meta().get(label, {}).get("title_hint")
        if isinstance(title, str) and title.strip():
            return title
        return label.rsplit("/", 1)[-1]

    def _semantic_hit_title_hint(self, query: RetrievalQuery, label: str) -> str | None:
        # The document is named from its indexed title, by the same rule as a
        # keyword hit, so it carries one name in both strategies.
        return self._title_hint(self._semantic_hit_title(label), getattr(query, "confidentiality_profile", None))

    def close(self) -> None:
        """Release what the service holds for its project; it cannot be used afterwards.

        The cache key is derived from the project's root key, so it is dropped
        before anything else, whatever happens below.  Python cannot clear the
        bytes, but nothing on the service refers to them any longer.
        """
        self._key = None
        self.vector_strategy.close()
