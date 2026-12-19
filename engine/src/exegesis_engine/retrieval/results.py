"""The result of one retrieval.

RetrievalResult carries a retrieval's hits, diagnostics, evidence and audit
reference.  Its promotion methods are the functions of ``retrieval.promotion``
bound to it; its serialized views are built in ``retrieval.bundles``.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from functools import cached_property
from typing import cast

from exegesis_engine.retrieval import promotion as _promotion
from exegesis_engine.retrieval.models import RetrievalDocHit, RetrievalHit, RetrievalQuery
from exegesis_engine.retrieval.promotion import _shares_promotion_memo
from exegesis_engine.retrieval.provenance_records import CitationClaims, read_live_citations


_CitationRows = tuple[
    list[tuple[RetrievalDocHit, CitationClaims]],
    list[tuple[RetrievalHit, CitationClaims]],
]


def _views():  # type: ignore[no-untyped-def]
    """Return ``retrieval.bundles``, which builds a result's serialized views.

    bundles imports the service, which imports this module, so bundles is
    imported when a view is first asked for, not when this module loads.
    """
    from exegesis_engine.retrieval import bundles

    return bundles


def _citation_status(
    require_citations: bool,
    *,
    doc_count: int,
    excerpt_count: int,
) -> dict[str, object]:
    """Return the status of the citations a retrieval can publish."""
    return {
        "required": require_citations,
        "available": bool(excerpt_count),
        "satisfied": (not require_citations) or bool(excerpt_count),
        "doc_count": doc_count,
        "excerpt_count": excerpt_count,
    }


@dataclass(frozen=True)
class RetrievalResult:
    """One retrieval's hits, diagnostics, evidence and audit reference.

    The promotion check that decides which hits may enter the context basket,
    and the builder of their promotion items, are defined in
    ``retrieval.promotion`` and shared with the evidence builder.
    ``retrieval.bundles`` builds the serialized views exposed by these methods.
    """

    query: RetrievalQuery
    doc_hits: list[RetrievalDocHit]
    hits: list[RetrievalHit]
    diagnostics: dict[str, object]
    evidence: dict[str, object]
    audit_ref: str
    result_fingerprint: str

    @_shares_promotion_memo
    def to_downstream_payload(self) -> dict[str, object]:
        """Return the stable retrieval contract for drafting/patching/research."""

        return _views().to_downstream_payload(self)

    @_shares_promotion_memo
    def citation_bundle(self) -> dict[str, object]:
        """Return deterministic doc/excerpt citations and query context for downstream flows."""

        return _views().citation_bundle(self)

    def as_downstream_payload(self) -> dict[str, object]:
        """Return the canonical downstream payload using result-oriented naming."""

        return self.to_downstream_payload()

    def as_dict(self) -> dict[str, object]:
        """Return a text-free summary for general serialization.

        Use to_downstream_payload or an explicit bundle method to request
        retrieval evidence.
        """

        return {
            "audit_ref": self.audit_ref,
            "result_fingerprint": self.result_fingerprint,
            "doc_count": len(self.doc_hits),
            "excerpt_count": len(self.hits),
        }

    @_shares_promotion_memo
    def source_bundle(self) -> dict[str, object]:
        """Return the deterministic retrieval source snapshot for downstream engine flows."""

        return _views().source_bundle(self)

    @_shares_promotion_memo
    def compact_source_bundle(self, *, format_version: int = 2) -> dict[str, object]:
        """Export a compact source for replay, with versions 1, 3, 4, and 5 available by request."""

        return _views().compact_source_bundle(self, format_version=format_version)

    @_shares_promotion_memo
    def retrieval_provenance_bundle(self) -> dict[str, object]:
        """Return the deterministic retrieval provenance snapshot for downstream engine flows."""

        return _views().retrieval_provenance_bundle(self)

    @_shares_promotion_memo
    def retrieval_doc_bundle(self) -> dict[str, object]:
        """Return the deterministic doc-focused snapshot for downstream engine flows."""

        return _views().retrieval_doc_bundle(self)

    @_shares_promotion_memo
    def retrieval_excerpt_bundle(self) -> dict[str, object]:
        """Return the deterministic excerpt-focused snapshot for downstream engine flows."""

        return _views().retrieval_excerpt_bundle(self)

    @_shares_promotion_memo
    def retrieval_context_bundle(self) -> dict[str, object]:
        """Return the canonical retrieval context for drafting, patching, and research flows."""

        return _views().retrieval_context_bundle(self)

    @_shares_promotion_memo
    def basket_promotion_items(self) -> list[dict[str, object]]:
        """Return deterministic excerpt references ready for context-basket promotion."""

        return self._memoized_items("basket_promotion_items", self._build_basket_promotion_items)

    # The promotion memo, the promotion check and the item builder live in
    # ``retrieval.promotion``; these bind them as methods of the result.
    _promotion_memo = _promotion._promotion_memo
    _memoized_items = _promotion._memoized_items
    _memoized_rejection_reason = _promotion._memoized_rejection_reason
    _first_hits_by_doc_id = _promotion._first_hits_by_doc_id
    _build_basket_promotion_items = _promotion._build_basket_promotion_items
    _hit_has_complete_basket_promotion_provenance = _promotion._hit_has_complete_basket_promotion_provenance
    _basket_promotion_rejection_reason = _promotion._basket_promotion_rejection_reason
    _matches_expected_doc_source_record = staticmethod(_promotion._matches_expected_doc_source_record)

    @_shares_promotion_memo
    def basket_promotion_rejection_items(self) -> list[dict[str, object]]:
        """Return deterministic evidence for FTS hits withheld from basket promotion."""

        return self._memoized_items(
            "basket_promotion_rejection_items",
            lambda: _views().build_basket_promotion_rejection_items(self),
        )

    @_shares_promotion_memo
    def retrieval_basket_promotion_bundle(self) -> dict[str, object]:
        """Return deterministic FTS evidence ready for context-basket promotion."""

        return _views().retrieval_basket_promotion_bundle(self)

    def _checked_citations(self, *, strict: bool = False) -> _CitationRows:
        memo = self._promotion_memo()
        if not strict and memo is not None and "checked_citations" in memo:
            return cast(_CitationRows, memo["checked_citations"])
        citations = read_live_citations(self.doc_hits, self.hits, strict=strict)
        if memo is not None:
            memo["checked_citations"] = citations
        return citations

    def _citation_status_snapshot(self) -> dict[str, object]:
        documents, excerpts = self._checked_citations()
        return _citation_status(
            self.query.constraints.require_citations,
            doc_count=len(documents),
            excerpt_count=len(excerpts),
        )


@dataclass(frozen=True)
class _RetrievalRun:
    """One audited run with shared detail bodies until public materialization."""

    query: RetrievalQuery
    doc_hits: list[RetrievalDocHit]
    hits: list[RetrievalHit]
    _diagnostics: dict[str, object]
    _evidence: dict[str, object]
    audit_ref: str
    result_fingerprint: str

    @property
    def retrieval_resolution(self) -> str:
        return cast(str, self._diagnostics["retrieval_resolution"])

    @property
    def fts_only_request_prefix(self) -> str | None:
        return cast(str | None, self._diagnostics["fts_only_request_prefix"])

    @cached_property
    def detailed_result(self) -> RetrievalResult:
        """Publish the established independent diagnostics and evidence views."""
        diagnostics = dict(self._diagnostics)
        evidence = dict(self._evidence)
        candidate = dict(cast(dict[str, object], diagnostics["candidate_resolution"]))
        candidate["lifecycle_filter"] = copy.deepcopy(candidate["lifecycle_filter"])
        diagnostics["candidate_resolution"] = candidate
        evidence["candidate_resolution"] = copy.deepcopy(candidate)

        manifest = dict(cast(dict[str, object], diagnostics["retrieval_manifest"]))
        evidence_manifest = dict(cast(dict[str, object], evidence["retrieval_manifest"]))
        lifecycle_filter = copy.deepcopy(manifest["lifecycle_filter"])
        manifest["lifecycle_filter"] = lifecycle_filter
        evidence_manifest["lifecycle_filter"] = lifecycle_filter
        diagnostics["retrieval_manifest"] = manifest
        evidence["retrieval_manifest"] = evidence_manifest
        diagnostics["retrieval_evidence"] = evidence
        return RetrievalResult(
            query=self.query,
            doc_hits=self.doc_hits,
            hits=self.hits,
            diagnostics=diagnostics,
            evidence=evidence,
            audit_ref=self.audit_ref,
            result_fingerprint=self.result_fingerprint,
        )
