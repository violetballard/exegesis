"""Fixed Search evidence projections for compact source version five."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, cast

from exegesis_engine.retrieval.fingerprints import (
    QUERY_CONSTRAINT_KEYS,
    fingerprint_promotion_rejection,
    stable_fingerprint,
)
from exegesis_engine.retrieval.policy import FTS_FIRST_POLICY
from exegesis_engine.retrieval.source_backing import _body_fingerprint, _matches_run, _project_compact_source_member

_DOC_CITATION_FIELDS = (
    "doc_id", "doc_type", "title_hint", "source_hash", "doc_fingerprint", "doc_identity_fingerprint",
    "query_fingerprint", "result_fingerprint", "doc_rank", "top_excerpt_id", "top_basket_item_id",
    "top_excerpt_fingerprint", "top_excerpt_lookup_fingerprint", "top_excerpt_text_hash",
    "top_excerpt_span", "top_matched_terms", "top_match_count", "retrieval_backend", "retrieval_mode",
    "source_strategy", "retrieval_source_strategy",
)
_EXCERPT_CITATION_FIELDS = (
    "doc_id", "excerpt_id", "basket_item_id", "doc_type", "source_hash", "doc_identity_fingerprint",
    "excerpt_fingerprint", "excerpt_lookup_fingerprint", "excerpt_text_hash", "query_fingerprint",
    "result_fingerprint", "doc_rank", "match_count", "matched_terms", "fts_rank", "rank", "span",
    "source_strategy", "retrieval_source_strategy", "retrieval_backend", "retrieval_mode",
)
_PROMOTION = "basket_promotion_item"
_REFUSAL = "basket_promotion_rejection_item"
_DOC_RECORD = "doc_source_record"
_DOC_RECORD_FINGERPRINT = "doc_source_record_fingerprint"
_DOC_RECORD_FINGERPRINTS = "doc_source_record_fingerprints"
_DOC_RECORD_REFERENCE = "source_doc_record_fingerprint"
_LIFECYCLE_TRANSITIONS = "retrieved_lifecycle_transitions"
_FTS_FIELD = "fts_match_query_fingerprint"
_EVIDENCE_FINGERPRINT = "retrieval_evidence_fingerprint"
_QUERY_CONSTRAINTS = "query_constraints"
_QUERY_CONSTRAINTS_FINGERPRINT = "query_constraints_fingerprint"
_RETRIEVAL_POLICY = "retrieval_policy"
_POLICY_FIELDS = tuple(FTS_FIRST_POLICY.as_snapshot())
_STRATEGY_SUMMARY = "strategy_run_summary"
_CITATION_STATUS = "citation_status"
_HitIdentity = tuple[str, str | None, Literal["fts", "vector"]]
_AuditSourceRecords = dict[tuple[str, str, str, str], dict[str, object]]
_HIT_FINGERPRINT_FIELDS = {
    "accepted": "promotion_item_fingerprint",
    "refused": "basket_promotion_rejection_fingerprint",
}


def _records(value: object, field: str) -> list[dict[str, object]]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError(f"malformed compact projection {field}")
    return cast(list[dict[str, object]], value)


def _ordered_citations(
    evidence: dict[str, object], collection: str, fields: tuple[str, ...],
) -> list[object]:
    rows = _records(evidence.get(collection), collection)
    required = set(fields)
    if any(not required <= row.keys() for row in rows):
        raise ValueError(f"malformed compact audit projection {collection}")
    return [{field: row[field] for field in fields} for row in rows]


def _audited_promotions(rows: list[dict[str, object]], fingerprint: str) -> list[dict[str, object]]:
    from exegesis_engine.retrieval.promotion import _with_promotion_item_fingerprint

    items: list[dict[str, object]] = []
    for row in rows:
        if _EVIDENCE_FINGERPRINT in row or "basket_item_fingerprint" not in row:
            raise ValueError("malformed compact audit promotion")
        item: dict[str, object] = {}
        for field, value in row.items():
            # The live builder appends the evidence digest to the route claims
            # before adding the Basket and publication fingerprints.
            if field == "basket_item_fingerprint":
                item[_EVIDENCE_FINGERPRINT] = fingerprint
            item[field] = value
        items.append(_with_promotion_item_fingerprint(item))
    return items


@dataclass(frozen=True)
class _HitPromotion:
    kind: Literal["accepted", "refused"]
    body: dict[str, object]

    def project(self, hit: dict[str, object], *, encode: bool) -> None:
        provenance = hit.get("provenance")
        if not isinstance(provenance, dict):
            raise ValueError("malformed compact promotion hit provenance")
        field = _PROMOTION if self.kind == "accepted" else _REFUSAL
        fingerprint = _HIT_FINGERPRINT_FIELDS[self.kind]
        for view in (hit, provenance):
            if (
                view.get(fingerprint) != self.body[fingerprint]
                or view.get("basket_item_id") != self.body.get("basket_item_id")
            ):
                raise ValueError("compact promotion hit conflicts with its owner")
            if self.kind == "accepted":
                if any(view.get(key) != self.body.get(key) for key in (
                    "doc_source_record", "doc_source_record_fingerprint",
                )):
                    raise ValueError("compact promotion conflicts with hit document source")
            else:
                reason = self.body.get("basket_promotion_rejection_reason")
                if view.get("rejection_reason") != reason or view.get("basket_promotion_rejection_reason") != reason:
                    raise ValueError("compact promotion refusal conflicts with hit reason")
            _project_slot(view, field, self.body, role=self.kind, encode=encode)
            _project_slot(view, f"{field}s", [self.body], role=self.kind, encode=encode)


def _project_slot(
    view: dict[str, object], field: str, body: dict[str, object] | list[object], *,
    role: str, encode: bool,
) -> None:
    digest = _body_fingerprint(body)
    reference = {"source_projection": role, "source_member_fingerprint": digest}
    value = view.get(field)
    if encode:
        if not isinstance(value, type(body)) or _body_fingerprint(value) != digest:
            raise ValueError(f"contradictory compact projection {field}")
        view[field] = reference
    else:
        if value != reference:
            raise ValueError(f"invalid compact projection reference {field}")
        view[field] = body


def _hit_identity(row: dict[str, object]) -> _HitIdentity:
    doc_id = row.get("doc_id")
    excerpt_id = row.get("excerpt_id")
    strategy = row.get("source_strategy")
    if (
        not isinstance(doc_id, str) or not doc_id
        or (excerpt_id is not None and not isinstance(excerpt_id, str))
        or (strategy != "fts" and strategy != "vector")
    ):
        raise ValueError("malformed compact promotion hit identity")
    return doc_id, excerpt_id, cast(Literal["fts", "vector"], strategy)


def _project_hit_promotions(
    source: dict[str, object], items: list[dict[str, object]], refusals: list[dict[str, object]], *,
    encode: bool,
) -> None:
    owners: dict[_HitIdentity, _HitPromotion] = {}
    for kind, rows in (("accepted", items), ("refused", refusals)):
        for row in rows:
            identity = _hit_identity(row)
            if (
                not identity[1] or identity in owners
                or row.get("result_fingerprint") != source.get("result_fingerprint")
            ):
                raise ValueError("invalid compact promotion owner identity")
            if kind == "accepted":
                if (
                    row.get("query_fingerprint") != source.get("query_fingerprint")
                    or row.get(_FTS_FIELD) != source.get(_FTS_FIELD)
                ):
                    raise ValueError("compact accepted promotion belongs to a different run")
                owners[identity] = _HitPromotion("accepted", row)
                continue
            fingerprint = _HIT_FINGERPRINT_FIELDS["refused"]
            reason = row.get("basket_promotion_rejection_reason")
            calculated = fingerprint_promotion_rejection(
                {field: value for field, value in row.items() if field != fingerprint},
            )
            if (
                row != calculated or not isinstance(reason, str) or not reason or row.get("rejection_reason") != reason
                or row.get("expected_query_fingerprint") != source.get("query_fingerprint")
                or row.get(f"expected_{_FTS_FIELD}") != source.get(_FTS_FIELD)
            ):
                raise ValueError("invalid compact promotion refusal owner")
            owners[identity] = _HitPromotion("refused", row)

    for hit in _records(source.get("excerpt_hits"), "excerpt_hits"):
        owner = owners.pop(_hit_identity(hit), None)
        provenance = hit.get("provenance")
        if not isinstance(provenance, dict):
            raise ValueError("malformed compact promotion hit provenance")
        for kind, field in (("accepted", _PROMOTION), ("refused", _REFUSAL)):
            if owner is None or owner.kind != kind:
                if any(field in view or f"{field}s" in view for view in (hit, provenance)):
                    raise ValueError("compact promotion hit has an unexpected owner")
        if owner is not None:
            owner.project(hit, encode=encode)
    if owners:
        raise ValueError("unreferenced compact promotion owner")


def _project_audit_source_records(rows: list[dict[str, object]], *, encode: bool) -> _AuditSourceRecords:
    """Keep the first exact signed source record in audit order."""
    from exegesis_engine.retrieval.promotion import _promotion_doc_source_record_fingerprint

    owners: _AuditSourceRecords = {}
    for row in rows:
        doc_id, _, strategy = _hit_identity(row)
        record = row.get(_DOC_RECORD)
        fingerprint = row.get(_DOC_RECORD_FINGERPRINT)
        if not isinstance(record, dict) or not isinstance(fingerprint, str):
            raise ValueError("invalid compact audit document source record")
        if not encode and _DOC_RECORD_REFERENCE in record:
            digest = record.get(_DOC_RECORD_REFERENCE)
            if record.keys() != {_DOC_RECORD_REFERENCE} or not isinstance(digest, str):
                raise ValueError("malformed compact audit document source reference")
            owner = owners.get((doc_id, strategy, fingerprint, digest))
            if owner is None:
                raise ValueError("unowned compact audit document source reference")
            row[_DOC_RECORD] = owner
            continue
        if (
            record.get("doc_id") != doc_id or record.get("source_strategy") != strategy
            or record.get(_DOC_RECORD_FINGERPRINT) != fingerprint
            or _promotion_doc_source_record_fingerprint(record) != fingerprint
        ):
            raise ValueError("invalid compact audit document source record")
        digest = _body_fingerprint(record)
        key = (doc_id, strategy, fingerprint, digest)
        if key in owners:
            if not encode:
                raise ValueError("inline compact audit document source record")
            row[_DOC_RECORD] = {_DOC_RECORD_REFERENCE: digest}
        else:
            owners[key] = record
    return owners


def _project_hit_source_records(
    source: dict[str, object], owners: _AuditSourceRecords, *, encode: bool,
) -> None:
    """Reuse the audit record only at an exact document source occurrence."""
    for collection in ("doc_hits", "excerpt_hits"):
        for hit in _records(source.get(collection), collection):
            doc_id, _, strategy = _hit_identity(hit)
            provenance = hit.get("provenance")
            if not isinstance(provenance, dict):
                raise ValueError("malformed compact document hit provenance")
            for view in (hit, provenance):
                record = view.get(_DOC_RECORD)
                fingerprint = view.get(_DOC_RECORD_FINGERPRINT)
                if not isinstance(record, dict):
                    continue
                if not encode and _DOC_RECORD_REFERENCE in record:
                    digest = record.get(_DOC_RECORD_REFERENCE)
                    if (
                        record.keys() != {_DOC_RECORD_REFERENCE}
                        or not isinstance(digest, str) or not isinstance(fingerprint, str)
                    ):
                        raise ValueError("malformed compact hit document source reference")
                    owner = owners.get((doc_id, strategy, fingerprint, digest))
                    if owner is None:
                        raise ValueError("unowned compact hit document source reference")
                    view[_DOC_RECORD] = owner
                elif isinstance(fingerprint, str):
                    digest = _body_fingerprint(record)
                    if (doc_id, strategy, fingerprint, digest) in owners:
                        if not encode:
                            raise ValueError("inline compact hit document source record")
                        view[_DOC_RECORD] = {_DOC_RECORD_REFERENCE: digest}


def _project_strategy_summary(
    source: dict[str, object], bodies: dict[str, object], promotion: dict[str, object], *, encode: bool,
) -> None:
    """Share the public summary. A withheld source can have different audit evidence."""
    summary = source.get(_STRATEGY_SUMMARY)
    query = source.get("query")
    if not isinstance(summary, dict) or summary.get("mode") != "retrieval_strategy_runs":
        raise ValueError("missing compact public strategy summary")
    if not isinstance(query, dict) or not isinstance(scope := query.get("scope"), str) or not scope:
        raise ValueError("missing compact public strategy summary scope")
    for view in (
        source.get("retrieval_citation_bundle"),
        source.get("retrieval_summary"),
        source.get("retrieval_doc_bundle"),
        source.get("retrieval_excerpt_bundle"),
        promotion,
        promotion.get("retrieval_provenance"),
        bodies.get("retrieval_provenance"),
    ):
        # The result summary carries the scope through its query fingerprint.
        if not isinstance(view, dict) or view.get("query_scope", scope) != scope or not _matches_run(source, view):
            raise ValueError("compact strategy summary belongs to a different retrieval run")
        _project_compact_source_member(summary, view, _STRATEGY_SUMMARY, dict, encode=encode)


def _project_query_constraints(
    source: dict[str, object], bodies: dict[str, object], evidence: dict[str, object],
    promotion: dict[str, object], rows: list[dict[str, object]], *, encode: bool,
) -> None:
    query = source.get("query")
    if (
        not isinstance(query, dict) or not isinstance(scope := query.get("scope"), str) or not scope
        or not isinstance(constraints := query.get("constraints"), dict)
    ):
        raise ValueError("missing compact query constraints owner")
    if tuple(constraints) != QUERY_CONSTRAINT_KEYS:
        raise ValueError("malformed compact query constraints owner")

    fingerprint = stable_fingerprint(constraints)
    adds = _records(source.get("basket_item_add_kwargs"), "basket_item_add_kwargs")
    for view in (
        evidence, *rows, *(add.get("payload") for add in adds),
        source.get("retrieval_citation_bundle"), source.get("retrieval_doc_bundle"),
        source.get("retrieval_excerpt_bundle"), promotion, promotion.get("retrieval_provenance"),
        bodies.get("retrieval_provenance"),
    ):
        if not isinstance(view, dict) or view.get("query_scope") != scope or not _matches_run(source, view):
            raise ValueError("compact query constraints belong to a different retrieval run")
        if _QUERY_CONSTRAINTS_FINGERPRINT in view and view[_QUERY_CONSTRAINTS_FINGERPRINT] != fingerprint:
            raise ValueError("contradictory compact query constraints fingerprint")
        _project_compact_source_member(constraints, view, _QUERY_CONSTRAINTS, dict, encode=encode)


def _project_retrieval_policy(
    source: dict[str, object], bodies: dict[str, object], evidence: dict[str, object],
    promotion: dict[str, object], rows: list[dict[str, object]], policy: dict[str, object], *, encode: bool,
) -> None:
    query = source.get("query")
    if (
        not isinstance(query, dict) or not isinstance(scope := query.get("scope"), str) or not scope
        or evidence.get("query_scope") != scope or not _matches_run(source, evidence)
    ):
        raise ValueError("invalid compact audit retrieval policy owner")

    # The signed manifest inherits the evidence's run and has its own FTS claim.
    manifest = evidence.get("retrieval_manifest")
    if not isinstance(manifest, dict) or manifest.get(_FTS_FIELD) != evidence.get(_FTS_FIELD):
        raise ValueError("compact retrieval policy manifest belongs to a different run")
    _project_compact_source_member(policy, manifest, _RETRIEVAL_POLICY, dict, encode=encode)
    _project_compact_source_member(policy, source, "policy", dict, encode=encode)

    def project(view: object, run: dict[str, object]) -> None:
        if not isinstance(view, dict) or view.get("query_scope", scope) != scope or not _matches_run(run, view):
            raise ValueError("compact retrieval policy belongs to a different run")
        _project_compact_source_member(policy, view, _RETRIEVAL_POLICY, dict, encode=encode)

    for view in (
        source.get("retrieval_citation_bundle"), source.get("retrieval_summary"),
        source.get("retrieval_doc_bundle"), source.get("retrieval_excerpt_bundle"),
        promotion, promotion.get("retrieval_provenance"), bodies.get("retrieval_provenance"),
        *rows,
    ):
        project(view, source)

    # A document led by a vector hit stores a null FTS claim in its provenance.
    vector_run = {**source, _FTS_FIELD: None}
    for collection in ("doc_hits", "excerpt_hits"):
        for hit in _records(source.get(collection), collection):
            project(hit, source)
            provenance = hit.get("provenance")
            strategy = hit.get("source_strategy")
            if not isinstance(provenance, dict) or provenance.get("source_strategy") != strategy:
                raise ValueError("compact retrieval policy hit source does not match its provenance")
            project(provenance, vector_run if collection == "doc_hits" and strategy == "vector" else source)


def _project_basket_add_policy(
    source: dict[str, object], items: list[dict[str, object]], policy: dict[str, object], *, encode: bool,
) -> None:
    from exegesis_engine.retrieval.promotion import (
        _check_promotion_value_kind,
        _promotion_value_as_stored,
        _with_promotion_item_fingerprint,
    )

    adds = _records(source.get("basket_item_add_kwargs"), "basket_item_add_kwargs")
    _check_promotion_value_kind("compact audit", _RETRIEVAL_POLICY, "mapping", policy)
    add_policy = cast(dict[str, object], _promotion_value_as_stored(_RETRIEVAL_POLICY, "mapping", policy))
    if len(adds) != len(items):
        raise ValueError("compact Basket Add differs from audit promotions")
    fingerprint = _HIT_FINGERPRINT_FIELDS["accepted"]
    for add, item in zip(adds, items, strict=True):
        payload = add.get("payload")
        if not isinstance(payload, dict) or add.get("item_id") != item.get("basket_item_id"):
            raise ValueError("compact Basket Add has a different audit promotion owner")
        if not encode:
            _project_slot(payload, _RETRIEVAL_POLICY, add_policy, role="basket_add_policy", encode=False)
        if (
            payload.get(fingerprint) != item[fingerprint]
            or _with_promotion_item_fingerprint(dict(payload))[fingerprint] != item[fingerprint]
        ):
            raise ValueError("compact Basket Add conflicts with its audit promotion")
        if encode:
            _project_slot(payload, _RETRIEVAL_POLICY, add_policy, role="basket_add_policy", encode=True)


def _project_citation_status(
    source: dict[str, object], bodies: dict[str, object], evidence: dict[str, object],
    promotion: dict[str, object], items: list[dict[str, object]], *, encode: bool,
) -> None:
    from exegesis_engine.retrieval.results import _citation_status

    query = source.get("query")
    if not isinstance(query, dict) or not isinstance(scope := query.get("scope"), str) or not scope:
        raise ValueError("missing compact citation status scope")
    constraints = query.get("constraints")
    owner = evidence.get(_CITATION_STATUS)
    if (
        not isinstance(constraints, dict) or not isinstance(required := constraints.get("require_citations"), bool)
        or not isinstance(owner, dict) or evidence.get("query_scope") != scope or not _matches_run(source, evidence)
    ):
        raise ValueError("invalid compact audit citation status owner")
    digest = _body_fingerprint(owner)
    if digest != _body_fingerprint(_citation_status(
        required,
        doc_count=len(_records(evidence.get("doc_citations"), "doc_citations")),
        excerpt_count=len(_records(evidence.get("excerpt_citations"), "excerpt_citations")),
    )):
        raise ValueError("invalid compact audit citation status owner")

    # These slots inherit the ordered evidence body's fingerprint. Basket Add
    # has its own role and is also checked against the signed promotion item.
    def project(view: object, marker: str, *, inherited_scope: bool = False) -> None:
        if (
            not isinstance(view, dict)
            or view.get("query_scope", scope if inherited_scope else None) != scope
            or not _matches_run(source, view)
        ):
            raise ValueError("compact citation status belongs to a different retrieval run")
        value = view.get(_CITATION_STATUS)
        if encode:
            if not isinstance(value, dict) or _body_fingerprint(value) != digest:
                raise ValueError("contradictory compact citation status projection")
            view[_CITATION_STATUS] = marker
        else:
            if value != marker:
                raise ValueError("invalid compact citation status reference")
            view[_CITATION_STATUS] = owner.copy()

    project(source, "audit", inherited_scope=True)
    project(source.get("retrieval_summary"), "audit", inherited_scope=True)
    for view in (
        source.get("retrieval_citation_bundle"), source.get("retrieval_doc_bundle"),
        source.get("retrieval_excerpt_bundle"), promotion, promotion.get("retrieval_provenance"),
        bodies.get("retrieval_provenance"), *items,
    ):
        project(view, "audit")
    for add in _records(source.get("basket_item_add_kwargs"), "basket_item_add_kwargs"):
        project(add.get("payload"), "basket_add")


def _project_document_evidence(
    source: dict[str, object], bodies: dict[str, object], evidence: dict[str, object],
    promotion: dict[str, object], *, encode: bool,
) -> None:
    from exegesis_engine.retrieval.promotion import _LIFECYCLE_TRANSITION_KEYS, _present_text_values

    query = source.get("query")
    manifest = evidence.get("retrieval_manifest")
    if (
        not isinstance(query, dict) or not isinstance(scope := query.get("scope"), str) or not scope
        or not isinstance(manifest, dict) or manifest.get(_FTS_FIELD) != source.get(_FTS_FIELD)
        or evidence.get("query_scope") != scope or not _matches_run(source, evidence)
    ):
        raise ValueError("invalid compact audit document evidence owner")

    transitions: list[dict[str, object]] = []
    claims: list[object] = []
    for hit in _records(source.get("doc_hits"), "doc_hits"):
        provenance = hit.get("provenance")
        if not isinstance(provenance, dict):
            raise ValueError("malformed compact document hit provenance")
        claims.append(provenance.get(_DOC_RECORD_FINGERPRINT))
        if provenance.get("lifecycle_status") is not None:
            transitions.append({
                "doc_id": hit.get("doc_id"),
                "lifecycle_status": provenance["lifecycle_status"],
                **{key: provenance.get(key) for key in _LIFECYCLE_TRANSITION_KEYS},
            })

    fingerprints = _present_text_values(iter(claims))
    if manifest.get(_DOC_RECORD_FINGERPRINTS) != fingerprints:
        raise ValueError("compact audit document fingerprint vector conflicts with document hits")

    summary = source.get("retrieval_summary")
    public = bodies.get("retrieval_provenance")
    nested = promotion.get("retrieval_provenance")
    if (
        not isinstance(summary, dict) or summary.get("query_scope", scope) != scope
        or not _matches_run(source, summary)
        or not isinstance(public, dict) or public.get("query_scope") != scope or not _matches_run(source, public)
        or not isinstance(nested, dict) or nested.get("query_scope") != scope or not _matches_run(source, nested)
    ):
        raise ValueError("compact document evidence belongs to a different retrieval run")

    owner = _records(public.get(_LIFECYCLE_TRANSITIONS), _LIFECYCLE_TRANSITIONS)
    if _body_fingerprint(owner) != _body_fingerprint(transitions):
        raise ValueError("compact public lifecycle transitions conflict with document hits")
    if owner:
        _project_compact_source_member(owner, nested, _LIFECYCLE_TRANSITIONS, list, encode=encode)
    elif nested.get(_LIFECYCLE_TRANSITIONS) != []:
        raise ValueError("contradictory empty compact lifecycle transitions")

    # The ordered vector inherits the audit manifest's authenticated digest.
    # A fixed slot marker is shorter than even a one-document vector.
    for view in (summary, public, nested):
        reference = "audit" if fingerprints else []
        if view.get(_DOC_RECORD_FINGERPRINTS) != (fingerprints if encode else reference):
            raise ValueError("invalid compact document fingerprint vector projection")
        view[_DOC_RECORD_FINGERPRINTS] = reference if encode else fingerprints.copy()


def _project_compact_audit_collections(
    source: dict[str, object], bodies: dict[str, object], *, encode: bool,
) -> None:
    """Keep audit-owned evidence and unaudited refusal diagnostics in distinct slots."""
    from exegesis_engine.retrieval.payload import _basket_promotion_links_from_items

    evidence = bodies.get("retrieval_evidence")
    citation = source.get("retrieval_citation_bundle")
    promotion = source.get("retrieval_basket_promotion_bundle")
    fingerprint = source.get(_EVIDENCE_FINGERPRINT)
    if (
        not isinstance(evidence, dict) or not isinstance(citation, dict) or not isinstance(promotion, dict)
        or not isinstance(fingerprint, str) or evidence.get(_EVIDENCE_FINGERPRINT) != fingerprint
    ):
        raise ValueError("missing compact audit projections")
    policy = evidence.get(_RETRIEVAL_POLICY)
    if not isinstance(policy, dict) or tuple(policy) != _POLICY_FIELDS:
        raise ValueError("invalid compact audit retrieval policy owner")

    _project_strategy_summary(source, bodies, promotion, encode=encode)
    _project_document_evidence(source, bodies, evidence, promotion, encode=encode)
    audit_items = _records(evidence.get(f"{_PROMOTION}s"), f"{_PROMOTION}s")
    if not encode:
        _project_query_constraints(source, bodies, evidence, promotion, audit_items, encode=False)
        _project_retrieval_policy(source, bodies, evidence, promotion, audit_items, policy, encode=False)
        _project_citation_status(source, bodies, evidence, promotion, audit_items, encode=False)
    items = _audited_promotions(audit_items, fingerprint) if encode else None
    owners = _project_audit_source_records(audit_items, encode=encode)
    if items is None:
        items = _audited_promotions(audit_items, fingerprint)
    _project_basket_add_policy(source, items, policy, encode=encode)
    refusals = _records(source.get(f"{_REFUSAL}s"), f"{_REFUSAL}s")
    if refusals:
        _project_compact_source_member(refusals, promotion, f"{_REFUSAL}s", list, encode=encode)
    elif promotion.get(f"{_REFUSAL}s") != []:
        raise ValueError("contradictory compact refusal collection")
    if not encode:
        _project_hit_source_records(source, owners, encode=False)
    _project_hit_promotions(source, items, refusals, encode=encode)
    if encode:
        _project_hit_source_records(source, owners, encode=True)

    projections: tuple[tuple[dict[str, object], str, list[object]], ...] = (
        (source, f"{_PROMOTION}s", list(items)),
        (source, "basket_promotion_links", list(_basket_promotion_links_from_items(list(items)))),
        (citation, "doc_citations", _ordered_citations(evidence, "doc_citations", _DOC_CITATION_FIELDS)),
        (citation, "excerpt_citations", _ordered_citations(evidence, "excerpt_citations", _EXCERPT_CITATION_FIELDS)),
    )
    for view, field, rows in projections:
        if rows:
            _project_slot(view, field, rows, role=field, encode=encode)
        elif view.get(field) != []:
            raise ValueError(f"contradictory empty compact projection {field}")
    if encode:
        _project_retrieval_policy(source, bodies, evidence, promotion, audit_items, policy, encode=True)
        _project_query_constraints(source, bodies, evidence, promotion, audit_items, encode=True)
        _project_citation_status(source, bodies, evidence, promotion, audit_items, encode=True)
