"""Typed records for the parts of a retrieval hit's provenance.

A hit's provenance is still stored and emitted as a plain mapping, because its
keys are part of fingerprints, stored promotion payloads and what the client
copies from a hit. The records here give the stages that write it and the
readers that copy from it one typed definition each. In the order the stages
run:

* ``KeywordHitProvenance`` is what the keyword strategy records for one
  excerpt row.
* ``MergedHitIdentity`` is the normalized source identity the merge records
  for each hit it accepts.
* ``FinalRankProvenance`` is what the final ranking adds: the output rank, the
  strategy's own score and rank, and the section and page neighbours.
* ``RunProvenance`` is what one retrieval run adds to every hit it returns.
  It is built once per run and emits its keys through a single ``to_dict``.
* ``DocumentExcerptProvenance`` is what the document stage adds to each
  excerpt hit, and ``DocHitProvenance`` the provenance of a document hit.
* ``PromotedField`` names a provenance value that a hit or document hit
  repeats at the top level of its ``as_dict`` output, the form that value must
  have, and the keys it may be read from. ``promoted_provenance_fields``
  applies a table of them.

This module has no runtime imports from the rest of the retrieval package.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING, ClassVar, Literal, cast

if TYPE_CHECKING:
    from exegesis_engine.retrieval.models import RetrievalDocHit, RetrievalHit

PromotedKind = Literal["text", "stripped_text", "int", "number", "list", "dict"]


@dataclass(frozen=True)
class CandidateEvidenceRef:
    """Link a hit or bundle to its caller-visible candidate and lifecycle evidence."""

    VERSION: ClassVar[int] = 1
    FIELDS: ClassVar[tuple[str, ...]] = (
        "candidate_evidence_schema_version",
        "candidate_resolution_fingerprint",
        "lifecycle_filter_fingerprint",
    )

    candidate_resolution_fingerprint: str
    lifecycle_filter_fingerprint: str

    @classmethod
    def claimed_fields(cls, snapshot: Mapping[str, object]) -> dict[str, object]:
        """Read a reference claim, retaining incomplete claims for validation."""
        if "candidate_evidence_schema_version" in snapshot or "candidate_resolution_fingerprint" in snapshot:
            return {key: snapshot[key] for key in cls.FIELDS if key in snapshot}
        return {}

    def to_dict(self) -> dict[str, object]:
        return {
            "candidate_evidence_schema_version": self.VERSION,
            "candidate_resolution_fingerprint": self.candidate_resolution_fingerprint,
            "lifecycle_filter_fingerprint": self.lifecycle_filter_fingerprint,
        }


@dataclass(frozen=True)
class RunProvenance:
    """What one retrieval run adds to the provenance of each hit it returns."""

    query_scope: str
    query_intent: str
    query_date_range: tuple[str, str] | None
    query_fingerprint: str
    candidate_doc_count: int
    candidate_evidence: CandidateEvidenceRef
    retrieval_backend: object
    retrieval_mode: object
    retrieval_resolution: str
    vector_strategy_status: str
    fallback_reason: str | None
    retrieval_policy: Mapping[str, object]

    @classmethod
    def from_policy(
        cls,
        *,
        query_scope: str,
        query_intent: str,
        query_date_range: tuple[str, str] | None,
        query_fingerprint: str,
        candidate_doc_count: int,
        candidate_evidence: CandidateEvidenceRef,
        retrieval_policy: Mapping[str, object],
        retrieval_resolution: str,
        vector_strategy_status: str,
        fallback_reason: str | None,
    ) -> "RunProvenance":
        """Build the record, taking the backend and mode from the policy.

        A policy without either key raises ``KeyError``.
        """
        return cls(
            query_scope=query_scope,
            query_intent=query_intent,
            query_date_range=query_date_range,
            query_fingerprint=query_fingerprint,
            candidate_doc_count=candidate_doc_count,
            candidate_evidence=candidate_evidence,
            retrieval_backend=retrieval_policy["retrieval_backend"],
            retrieval_mode=retrieval_policy["retrieval_mode"],
            retrieval_resolution=retrieval_resolution,
            vector_strategy_status=vector_strategy_status,
            fallback_reason=fallback_reason,
            retrieval_policy=retrieval_policy,
        )

    def to_dict(self) -> dict[str, object]:
        """Return the run's provenance keys, in their recorded order.

        Every call returns fresh copies of the nested values, so each hit owns
        its own copy and no hit can change another's.
        """
        return {
            "query_scope": self.query_scope,
            "query_intent": self.query_intent,
            "query_date_range": list(self.query_date_range) if self.query_date_range is not None else None,
            "query_fingerprint": self.query_fingerprint,
            "candidate_doc_count": self.candidate_doc_count,
            **self.candidate_evidence.to_dict(),
            "retrieval_backend": self.retrieval_backend,
            "retrieval_mode": self.retrieval_mode,
            "retrieval_resolution": self.retrieval_resolution,
            "vector_strategy_status": self.vector_strategy_status,
            "fallback_reason": self.fallback_reason,
            "retrieval_policy": copy.deepcopy(self.retrieval_policy),
        }


@dataclass(frozen=True)
class KeywordHitProvenance:
    """What the keyword strategy records for one excerpt row it returns.

    The same value is emitted under more than one name where the provenance
    format records it so: ``doc_type`` also as ``source_type``; ``text`` as
    ``snippet``; ``text_hash`` as ``snippet_text_hash``, ``hash`` and
    ``excerpt_text_hash``; and the strategy as ``source_strategy`` and
    ``retrieval_source_strategy``.  The record holds each value once.

    ``lifecycle_transitions`` and ``structure_refs`` are emitted in their own
    order after the fixed keys; none of their keys is a fixed key.  The
    optional values (``confidentiality_profile``, ``source_ref_scope`` when
    empty, ``title_hint`` and the query values) are emitted only when given.
    """

    source_strategy: ClassVar[str] = "fts"

    doc_id: str
    source_hash: str
    doc_type: str
    lifecycle_status: str
    excerpt_id: str
    text: str
    text_hash: str
    span: Mapping[str, object]
    matched_terms: tuple[str, ...]
    rank: int | None
    fts_rank: float | None
    retrieval_backend: str
    retrieval_mode: str
    retrieval_policy: Mapping[str, object]
    doc_identity_fingerprint: str
    excerpt_lookup_fingerprint: str
    excerpt_fingerprint: str
    confidentiality_profile: str | None = None
    lifecycle_transitions: Mapping[str, str] = field(default_factory=dict)
    structure_refs: Mapping[str, object] = field(default_factory=dict)
    source_ref_scope: Mapping[str, str] = field(default_factory=dict)
    title_hint: str | None = None
    query_scope: str | None = None
    query_intent: str | None = None
    query_date_range: tuple[str, str] | None = None
    query_fingerprint: str | None = None
    fts_match_query_fingerprint: str | None = None
    candidate_doc_count: int | None = None

    def to_dict(self) -> dict[str, object]:
        """Return the row's provenance keys, in their recorded order, as fresh copies."""
        provenance: dict[str, object] = {
            "doc_id": self.doc_id,
            "source_hash": self.source_hash,
            "doc_type": self.doc_type,
            "source_type": self.doc_type,
            "lifecycle_status": self.lifecycle_status,
            "excerpt_id": self.excerpt_id,
            "snippet": self.text,
            "snippet_text_hash": self.text_hash,
            "span": copy.deepcopy(dict(self.span)),
            "hash": self.text_hash,
            "excerpt_text_hash": self.text_hash,
            "excerpt_text_length": len(self.text),
            "matched_terms": list(self.matched_terms),
            "match_count": len(self.matched_terms),
            "rank": self.rank,
            "fts_rank": self.fts_rank,
            "source_strategy": self.source_strategy,
            "retrieval_source_strategy": self.source_strategy,
            "retrieval_backend": self.retrieval_backend,
            "retrieval_mode": self.retrieval_mode,
            "retrieval_policy": copy.deepcopy(dict(self.retrieval_policy)),
            "doc_identity_fingerprint": self.doc_identity_fingerprint,
        }
        if self.confidentiality_profile is not None:
            provenance["confidentiality_profile"] = self.confidentiality_profile
        provenance.update(self.lifecycle_transitions)
        provenance.update(copy.deepcopy(dict(self.structure_refs)))
        if self.source_ref_scope:
            provenance["source_ref_scope"] = dict(self.source_ref_scope)
        if self.title_hint is not None:
            provenance["title_hint"] = self.title_hint
        provenance["excerpt_lookup_fingerprint"] = self.excerpt_lookup_fingerprint
        if self.query_scope is not None:
            provenance["query_scope"] = self.query_scope
        if self.query_intent is not None:
            provenance["query_intent"] = self.query_intent
        if self.query_date_range is not None:
            provenance["query_date_range"] = list(self.query_date_range)
        if self.query_fingerprint is not None:
            provenance["query_fingerprint"] = self.query_fingerprint
        if self.fts_match_query_fingerprint is not None:
            provenance["fts_match_query_fingerprint"] = self.fts_match_query_fingerprint
        if self.candidate_doc_count is not None:
            provenance["candidate_doc_count"] = self.candidate_doc_count
        provenance["excerpt_fingerprint"] = self.excerpt_fingerprint
        return provenance


@dataclass(frozen=True)
class MergedHitIdentity:
    """The source identity the merge records for each hit it accepts.

    Basket promotion reads a hit's identity from its provenance, so once the
    merge accepts a hit the provenance carries the normalized document and
    excerpt ids and the hit's strategy (under both of its names), whatever the
    strategy recorded.  The excerpt id is recorded only when the hit has one.
    """

    doc_id: str
    excerpt_id: str | None
    source_strategy: str

    @staticmethod
    def read_source_strategy(canonical: object, alias: object) -> str | None:
        """Read two optional names for one strategy, retaining the selected spelling."""
        if canonical is not None and not isinstance(canonical, str):
            raise ValueError("invalid retrieval_source_strategy")
        if alias is not None and not isinstance(alias, str):
            raise ValueError("invalid source_strategy")
        if (
            canonical is not None
            and alias is not None
            and canonical.strip().casefold() != alias.strip().casefold()
        ):
            raise ValueError("contradictory source_strategy aliases")
        return canonical if canonical is not None else alias

    def to_dict(self) -> dict[str, object]:
        identity: dict[str, object] = {"doc_id": self.doc_id}
        if self.excerpt_id is not None:
            identity["excerpt_id"] = self.excerpt_id
        identity["source_strategy"] = self.source_strategy
        identity["retrieval_source_strategy"] = self.source_strategy
        return identity


@dataclass(frozen=True)
class FinalRankProvenance:
    """What the final ranking adds to a hit's provenance.

    ``rank`` is the output rank, recorded as ``hybrid_rank`` and ``rank``.
    ``strategy_score`` is the finite score the strategy gave the hit before
    rank normalization (``None`` when it was not finite), and ``source_rank``
    the rank the strategy recorded (``None`` when it recorded no integer
    rank). The section and page neighbours are the other output excerpts of
    the same document section or page.
    """

    vector_strategy: ClassVar[str] = "vector"
    fts_strategy: ClassVar[str] = "fts"

    rank: int
    source_strategy: object
    strategy_score: float | None = None
    source_rank: int | None = None
    section_id: str | None = None
    section_neighbors: tuple[str, ...] = ()
    page_number: int | None = None
    page_neighbors: tuple[str, ...] = ()
    exact_match: bool = False

    @staticmethod
    def read_rank(rank: object, *aliases: object) -> int | None:
        """Read one positive final rank, requiring any stated aliases to agree."""
        if not isinstance(rank, int) or isinstance(rank, bool) or rank < 1:
            return None
        if any(
            alias is not None and (not isinstance(alias, int) or isinstance(alias, bool) or alias != rank)
            for alias in aliases
        ):
            return None
        return rank

    def apply_to(self, provenance: Mapping[str, object]) -> dict[str, object]:
        """Return a copy of ``provenance`` carrying the final ranking's keys.

        The strategy's score replaces the other strategy's score key, and the
        strategy's rank is recorded only where no earlier stage recorded one,
        so each key keeps its earlier value and position.
        """
        out = dict(provenance)
        if self.strategy_score is not None:
            out["strategy_score"] = self.strategy_score
            if self.source_strategy == self.vector_strategy:
                out["vector_strategy_score"] = self.strategy_score
                out.pop("fts_strategy_score", None)
            elif self.source_strategy == self.fts_strategy:
                out["fts_strategy_score"] = self.strategy_score
                out.pop("vector_strategy_score", None)
        if self.source_rank is not None:
            out.setdefault("source_rank", self.source_rank)
            if self.source_strategy == self.vector_strategy:
                out.setdefault("vector_rank", self.source_rank)
            elif self.source_strategy == self.fts_strategy:
                out.setdefault("fts_output_rank", self.source_rank)
        out["hybrid_rank"] = self.rank
        out["rank"] = self.rank
        if self.section_id is not None:
            out["section_id"] = self.section_id
            out["section_neighbors"] = list(self.section_neighbors)
            out["is_section_neighbor"] = bool(self.section_neighbors)
        if self.page_number is not None:
            out["page_number"] = self.page_number
            out["page_neighbors"] = list(self.page_neighbors)
            out["is_page_neighbor"] = bool(self.page_neighbors)
        if self.exact_match:
            out["exact_match"] = True
            out["exact_term_match"] = True
        return out


def _citation_text(value: object) -> str | None:
    """An optional claim, retaining the original bytes when supplied."""
    return value if isinstance(value, str) and value.strip() else None


@dataclass(frozen=True)
class CitationClaims:
    """Comparable claims of a citation before choosing its wire presentation."""

    strategy: str | None
    doc_type: str | None
    digest: str | None
    final_rank: int | None

    @staticmethod
    def top_binding(
        fields: Mapping[str, object], doc_id: object, excerpt_id: object,
        *, compact_run: Mapping[str, object] | None = None,
    ) -> tuple[str, ...] | None:
        """Bind a top citation only to the same issued document and excerpt."""
        result_fingerprint = _citation_text(fields.get("result_fingerprint"))
        query_fingerprint = _citation_text(fields.get("query_fingerprint"))
        match_fingerprint = _citation_text(fields.get("fts_match_query_fingerprint"))
        source: tuple[str, ...] = ()
        if (
            compact_run is not None
            and "fts_match_query_fingerprint" not in fields
            and result_fingerprint == compact_run.get("result_fingerprint")
            and query_fingerprint == compact_run.get("query_fingerprint")
        ):
            match_fingerprint = _citation_text(compact_run.get("fts_match_query_fingerprint"))
            # Compare compact rows under the same bundle authority. A row
            # naming its own match fingerprint retains its own binding.
            source = ("compact",)
        components = (
            result_fingerprint, query_fingerprint, match_fingerprint,
            _citation_text(fields.get("doc_identity_fingerprint")), _citation_text(doc_id), _citation_text(excerpt_id),
        )
        return (*source, *cast(tuple[str, ...], components)) if all(components) else None

    def check_top_excerpt(self, document_fields: Mapping[str, object]) -> None:
        """Compare the document's stated claims with the selected excerpt."""
        top_digest = _citation_text(document_fields.get("top_excerpt_text_hash"))
        if top_digest is not None and self.digest is not None and top_digest != self.digest:
            raise ValueError("contradictory top excerpt text digest in FTS citation")
        top_rank = document_fields.get("top_excerpt_rank")
        if top_rank is not None and self.final_rank is not None and (
            FinalRankProvenance.read_rank(self.final_rank, top_rank) is None
        ):
            raise ValueError("contradictory top excerpt rank in FTS citation")
        doc_type = _citation_text(document_fields.get("doc_type"))
        if doc_type is not None and self.doc_type is not None and doc_type != self.doc_type:
            raise ValueError("contradictory top excerpt document type in FTS citation")

    @classmethod
    def read(
        cls,
        fields: Mapping[str, object],
        *,
        bound_strategy: str | None = None,
        hit_text: str | None = None,
        top_hit: CitationClaims | None = None,
        from_live_hit: bool = False,
    ) -> CitationClaims:
        strategy = MergedHitIdentity.read_source_strategy(
            fields.get("retrieval_source_strategy"), fields.get("source_strategy"),
        )
        MergedHitIdentity.read_source_strategy(strategy, bound_strategy)
        doc_type = _citation_text(fields.get("doc_type"))
        digest = _citation_text(fields.get("excerpt_text_hash"))
        rank = fields.get("rank")
        canonical_rank = fields.get("hybrid_rank")
        final_rank = FinalRankProvenance.read_rank(canonical_rank if canonical_rank is not None else rank, rank)
        if canonical_rank is not None and rank is not None and final_rank is None:
            raise ValueError("contradictory final rank in citation")

        stated_text = _citation_text(fields.get("excerpt_text"))
        text = _citation_text(hit_text) or stated_text
        if (bound_strategy or strategy) == "fts" and _citation_text(
            fields.get("fts_match_query_fingerprint")
        ) is not None:
            source_type = _citation_text(fields.get("source_type"))
            if doc_type is not None and source_type is not None and doc_type != source_type:
                raise ValueError("contradictory document type in FTS citation")
            snippet = _citation_text(fields.get("snippet"))
            if text is not None and any(claim is not None and text != claim for claim in (stated_text, snippet)):
                raise ValueError("contradictory excerpt text in FTS citation")
            text = text or snippet
            digests = (digest,)
            if from_live_hit:
                digests += (_citation_text(fields.get("hash")), _citation_text(fields.get("snippet_text_hash")))
            stated = {value for value in digests if value is not None}
            try:
                actual = sha256(text.encode("utf-8")).hexdigest() if text is not None and stated else None
            except UnicodeEncodeError:
                raise ValueError("invalid excerpt text in FTS citation") from None
            if len(stated) > 1 or (actual is not None and actual not in stated):
                raise ValueError("contradictory excerpt text digest in FTS citation")
            if top_hit is not None:
                top_hit.check_top_excerpt(fields)
        stated_type = fields.get("doc_type")
        return cls(
            strategy, stated_type if isinstance(stated_type, str) else None,
            digest or _citation_text(fields.get("hash")), final_rank,
        )


def read_live_citations(
    doc_hits: list[RetrievalDocHit],
    hits: list[RetrievalHit],
    *,
    strict: bool,
) -> tuple[list[tuple[RetrievalDocHit, CitationClaims]], list[tuple[RetrievalHit, CitationClaims]]]:
    """Verify cited hits and their exact top-document references before projection."""
    excerpts: list[tuple[RetrievalHit, CitationClaims]] = []
    top_candidates: dict[tuple[str, ...], CitationClaims | None] = {}
    refused_bindings: set[tuple[str, ...]] = set()
    for hit in hits:
        if hit.excerpt_id is None:
            continue
        binding = CitationClaims.top_binding(hit.provenance, hit.doc_id, hit.excerpt_id)
        try:
            claims = CitationClaims.read(
                hit.provenance, bound_strategy=hit.source_strategy, hit_text=hit.excerpt_text,
                from_live_hit=True,
            )
        except ValueError:
            if strict:
                raise
            if binding is not None:
                refused_bindings.add(binding)
            continue
        if binding is not None:
            top_candidates[binding] = None if binding in top_candidates else claims
        excerpts.append((hit, claims))

    documents: list[tuple[RetrievalDocHit, CitationClaims]] = []
    for hit in doc_hits:
        binding = CitationClaims.top_binding(hit.provenance, hit.doc_id, hit.top_excerpt_id)
        if binding is not None and binding in refused_bindings:
            continue
        top_hit = top_candidates.get(binding) if binding is not None else None
        try:
            claims = CitationClaims.read(hit.provenance, bound_strategy=hit.source_strategy, top_hit=top_hit)
        except ValueError:
            if strict:
                raise
            continue
        documents.append((hit, claims))
    return documents, excerpts


@dataclass(frozen=True)
class SemanticHitProvenance:
    """The canonical document and strategy rank supplied by semantic search."""

    document_version: str | None
    source_document_id: str
    native_rank: int

    def to_dict(self) -> dict[str, object]:
        return {
            "doc_version": self.document_version,
            "source_document_id": self.source_document_id,
            "rank": self.native_rank,
        }


@dataclass(frozen=True)
class DocumentExcerptProvenance:
    """What the document stage adds to each excerpt hit of a document.

    ``doc_source_record`` is emitted as given, together with the fingerprint
    it carries; a record without one raises ``KeyError``.
    """

    doc_fingerprint: str
    doc_source_record: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return {
            "doc_fingerprint": self.doc_fingerprint,
            "doc_source_record": self.doc_source_record,
            "doc_source_record_fingerprint": self.doc_source_record["doc_source_record_fingerprint"],
        }


@dataclass(frozen=True)
class DocHitProvenance:
    """The provenance of a document hit: the document, its top hit and the run.

    Values the document hit repeats under a second name are held once: the
    document type is also emitted as ``source_type``; the top hit's strategy as
    ``top_retrieval_source_strategy``, ``source_strategy`` and
    ``retrieval_source_strategy`` (a document is found by the strategy of its
    top hit); its match-query fingerprint as ``top_fts_match_query_fingerprint``.
    The ``top_*`` values read from the top hit's provenance are emitted as
    read. The policy is shallow-copied, the source record is deep-copied, and
    candidate and lifecycle evidence are linked by their fingerprints.
    """

    doc_id: str
    source_hash: str
    doc_type: str
    lifecycle_status: str
    lifecycle_updated_at: object
    lifecycle_transition_fingerprint: object
    lifecycle_transition_source_hash: object
    lifecycle_previous_status: object
    query_fingerprint: str | None
    fts_match_query_fingerprint: object
    excerpt_ids: tuple[str, ...]
    top_excerpt_id: str | None
    top_basket_item_id: object
    top_excerpt_hash: object
    top_excerpt_text_hash: str
    top_excerpt_text_length: int
    top_excerpt_fingerprint: str
    top_excerpt_lookup_fingerprint: str
    top_excerpt_span: object
    top_matched_terms: object
    top_match_count: object
    top_excerpt_rank: object
    top_source_strategy: str
    top_fts_rank: object
    top_strategy_score: object
    retrieval_backend: object
    retrieval_policy: Mapping[str, object]
    doc_rank: int
    doc_identity_fingerprint: str
    doc_fingerprint: str
    doc_source_record: Mapping[str, object]
    excerpt_count: int
    retrieval_mode: object
    query_scope: str
    query_intent: str
    query_date_range: tuple[str, str] | None
    candidate_doc_count: int | None
    candidate_evidence: CandidateEvidenceRef | None

    def to_dict(self) -> dict[str, object]:
        """Return the document hit's provenance keys, in their recorded order."""
        return {
            "doc_id": self.doc_id,
            "source_hash": self.source_hash,
            "doc_type": self.doc_type,
            "source_type": self.doc_type,
            "lifecycle_status": self.lifecycle_status,
            # Lifecycle transitions are document state, not strategy-hit
            # state. A vector-first hit does not necessarily include the
            # FTS metadata, so the document's own values are recorded here.
            "lifecycle_updated_at": self.lifecycle_updated_at,
            "lifecycle_transition_fingerprint": self.lifecycle_transition_fingerprint,
            "lifecycle_transition_source_hash": self.lifecycle_transition_source_hash,
            "lifecycle_previous_status": self.lifecycle_previous_status,
            "query_fingerprint": self.query_fingerprint,
            "fts_match_query_fingerprint": self.fts_match_query_fingerprint,
            "excerpt_ids": list(self.excerpt_ids),
            "top_excerpt_id": self.top_excerpt_id,
            "top_basket_item_id": self.top_basket_item_id,
            "top_excerpt_hash": self.top_excerpt_hash,
            "top_excerpt_text_hash": self.top_excerpt_text_hash,
            "top_excerpt_text_length": self.top_excerpt_text_length,
            "top_excerpt_fingerprint": self.top_excerpt_fingerprint,
            "top_excerpt_lookup_fingerprint": self.top_excerpt_lookup_fingerprint,
            "top_excerpt_span": self.top_excerpt_span,
            "top_matched_terms": self.top_matched_terms,
            "top_match_count": self.top_match_count,
            "top_excerpt_rank": self.top_excerpt_rank,
            "top_source_strategy": self.top_source_strategy,
            "top_retrieval_source_strategy": self.top_source_strategy,
            "top_fts_rank": self.top_fts_rank,
            "top_strategy_score": self.top_strategy_score,
            "top_fts_match_query_fingerprint": self.fts_match_query_fingerprint,
            "retrieval_backend": self.retrieval_backend,
            "retrieval_policy": dict(self.retrieval_policy),
            "doc_rank": self.doc_rank,
            "doc_identity_fingerprint": self.doc_identity_fingerprint,
            "doc_fingerprint": self.doc_fingerprint,
            "doc_source_record": copy.deepcopy(self.doc_source_record),
            "doc_source_record_fingerprint": self.doc_source_record["doc_source_record_fingerprint"],
            "excerpt_count": self.excerpt_count,
            "source_strategy": self.top_source_strategy,
            "retrieval_source_strategy": self.top_source_strategy,
            "retrieval_mode": self.retrieval_mode,
            "query_scope": self.query_scope,
            "query_intent": self.query_intent,
            "query_date_range": list(self.query_date_range) if self.query_date_range is not None else None,
            "candidate_doc_count": self.candidate_doc_count,
            **(self.candidate_evidence.to_dict() if self.candidate_evidence is not None else {}),
        }


@dataclass(frozen=True)
class PromotedField:
    """A provenance value repeated at the top level of a hit's ``as_dict``.

    The value is read from ``key``; when ``fallback_keys`` are given, each is
    tried in turn while the value read so far is falsy. It is emitted under
    ``key`` only when it has the form ``kind`` names:

    * ``text``: a non-empty string, emitted as stored;
    * ``stripped_text``: a string that is not blank, emitted stripped;
    * ``int``: an ``int`` (a ``bool`` is an ``int``);
    * ``number``: an ``int`` or ``float``;
    * ``list`` / ``dict``: emitted as a deep copy.
    """

    key: str
    kind: PromotedKind
    fallback_keys: tuple[str, ...] = ()

    def raw_value(self, provenance: Mapping[str, object]) -> object:
        """Read the value before applying a projection's presentation rules."""
        value = provenance.get(self.key)
        for fallback_key in self.fallback_keys:
            value = value or provenance.get(fallback_key)
        return value

    def read(self, provenance: Mapping[str, object]) -> tuple[bool, object]:
        """Return whether the value is emitted, and the value to emit."""
        value = self.raw_value(provenance)
        kind = self.kind
        if kind == "text":
            return (isinstance(value, str) and bool(value)), value
        if kind == "stripped_text":
            if isinstance(value, str) and value.strip():
                return True, value.strip()
            return False, None
        if kind == "int":
            return isinstance(value, int), value
        if kind == "number":
            return isinstance(value, (int, float)), value
        if kind == "list":
            return (True, copy.deepcopy(value)) if isinstance(value, list) else (False, None)
        if kind == "dict":
            return (True, copy.deepcopy(value)) if isinstance(value, dict) else (False, None)
        raise ValueError(f"unknown promoted field kind: {kind!r}")


def promoted_provenance_fields(
    provenance: Mapping[str, object],
    fields: tuple[PromotedField, ...],
) -> dict[str, object]:
    """Return the fields of ``fields`` that ``provenance`` holds in their form, in table order."""
    promoted: dict[str, object] = {}
    for promoted_field in fields:
        present, value = promoted_field.read(provenance)
        if present:
            promoted[promoted_field.key] = value
    return promoted


_QUERY_FIELDS = (
    PromotedField("query_fingerprint", "text"),
    PromotedField("fts_match_query_fingerprint", "text"),
    PromotedField("query_scope", "text"),
    PromotedField("query_intent", "text"),
    PromotedField("query_date_range", "list"),
)
_RUN_ROUTE_FIELDS = (
    PromotedField("retrieval_backend", "text"),
    PromotedField("retrieval_mode", "text"),
)
_RUN_RESULT_FIELDS = (
    PromotedField("candidate_doc_count", "int"),
    PromotedField("result_fingerprint", "text"),
)
_DOC_TYPE_FIELDS = (
    PromotedField("doc_type", "text"),
    PromotedField("source_type", "stripped_text"),
)
_DOC_FINGERPRINT = PromotedField("doc_fingerprint", "text")
_DOC_IDENTITY_FINGERPRINT = PromotedField("doc_identity_fingerprint", "text")
_DOC_SOURCE_RECORD_FINGERPRINT = PromotedField("doc_source_record_fingerprint", "text")
_TOP_EXCERPT_FINGERPRINT = PromotedField("top_excerpt_fingerprint", "text")
_TOP_BASKET_ITEM_ID = PromotedField("top_basket_item_id", "text")
_TOP_EXCERPT_LOOKUP_FINGERPRINT = PromotedField("top_excerpt_lookup_fingerprint", "text")
_TOP_EXCERPT_TEXT_HASH = PromotedField("top_excerpt_text_hash", "text")
_EXCERPT_FINGERPRINT = PromotedField("excerpt_fingerprint", "text")
_EXCERPT_LOOKUP_FINGERPRINT = PromotedField("excerpt_lookup_fingerprint", "text")
_EXCERPT_TEXT_HASH = PromotedField("excerpt_text_hash", "text", fallback_keys=("hash",))
_DOC_RANK = PromotedField("doc_rank", "int")
_RANK = PromotedField("rank", "int")


@dataclass(frozen=True)
class DocumentFingerprintClaims:
    """Document values used in fingerprints and summaries, before text filtering.

    The manifest hashes and primary summary keep the raw values, including
    sparse SDK claims. The ordered fingerprint lists filter those same values.
    """

    doc_fingerprint: object
    doc_identity_fingerprint: object
    doc_source_record_fingerprint: object
    top_excerpt_fingerprint: object
    top_basket_item_id: object
    top_excerpt_lookup_fingerprint: object
    top_excerpt_text_hash: object
    doc_rank: object

    @classmethod
    def read(cls, provenance: Mapping[str, object]) -> DocumentFingerprintClaims:
        return cls(
            doc_fingerprint=_DOC_FINGERPRINT.raw_value(provenance),
            doc_identity_fingerprint=_DOC_IDENTITY_FINGERPRINT.raw_value(provenance),
            doc_source_record_fingerprint=_DOC_SOURCE_RECORD_FINGERPRINT.raw_value(provenance),
            top_excerpt_fingerprint=_TOP_EXCERPT_FINGERPRINT.raw_value(provenance),
            top_basket_item_id=_TOP_BASKET_ITEM_ID.raw_value(provenance),
            top_excerpt_lookup_fingerprint=_TOP_EXCERPT_LOOKUP_FINGERPRINT.raw_value(provenance),
            top_excerpt_text_hash=_TOP_EXCERPT_TEXT_HASH.raw_value(provenance),
            doc_rank=_DOC_RANK.raw_value(provenance),
        )


@dataclass(frozen=True)
class ExcerptFingerprintClaims:
    """Excerpt values used in fingerprints and summaries, before text filtering."""

    excerpt_fingerprint: object
    excerpt_lookup_fingerprint: object
    excerpt_text_hash: object
    rank: object

    @classmethod
    def read(cls, provenance: Mapping[str, object]) -> ExcerptFingerprintClaims:
        return cls(
            excerpt_fingerprint=_EXCERPT_FINGERPRINT.raw_value(provenance),
            excerpt_lookup_fingerprint=_EXCERPT_LOOKUP_FINGERPRINT.raw_value(provenance),
            excerpt_text_hash=_EXCERPT_TEXT_HASH.raw_value(provenance),
            rank=_RANK.raw_value(provenance),
        )


# The provenance values a hit repeats at the top level of its as_dict output.
HIT_PROMOTED_FIELDS: tuple[PromotedField, ...] = (
    *_QUERY_FIELDS,
    PromotedField("source_hash", "text"),
    *_DOC_TYPE_FIELDS,
    *_RUN_RESULT_FIELDS,
    _DOC_RANK,
    PromotedField("fts_rank", "number"),
    *_RUN_ROUTE_FIELDS,
    _DOC_FINGERPRINT,
    _DOC_IDENTITY_FINGERPRINT,
    _EXCERPT_FINGERPRINT,
    _EXCERPT_LOOKUP_FINGERPRINT,
    _EXCERPT_TEXT_HASH,
    PromotedField("snippet_text_hash", "text"),
    _RANK,
    PromotedField("matched_terms", "list"),
    PromotedField("match_count", "int"),
    PromotedField("retrieval_policy", "dict"),
)

# The provenance values a document hit repeats at the top level of its as_dict output.
DOC_HIT_PROMOTED_FIELDS: tuple[PromotedField, ...] = (
    *_QUERY_FIELDS,
    *_RUN_RESULT_FIELDS,
    *_RUN_ROUTE_FIELDS,
    *_DOC_TYPE_FIELDS,
    _DOC_FINGERPRINT,
    _DOC_IDENTITY_FINGERPRINT,
    PromotedField("doc_source_record", "dict"),
    _DOC_SOURCE_RECORD_FINGERPRINT,
    _TOP_EXCERPT_FINGERPRINT,
    _TOP_BASKET_ITEM_ID,
    _TOP_EXCERPT_LOOKUP_FINGERPRINT,
    _TOP_EXCERPT_TEXT_HASH,
    PromotedField("top_excerpt_span", "dict"),
    PromotedField("top_excerpt_rank", "int"),
    PromotedField("top_fts_rank", "number"),
    PromotedField("retrieval_policy", "dict"),
)
