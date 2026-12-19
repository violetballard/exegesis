"""Single-owner retrieval evidence for live assembly and compact replay."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from exegesis_engine.audit.redaction import sanitize_audit_payload
from exegesis_engine.retrieval.fingerprints import stable_fingerprint

if TYPE_CHECKING:
    from exegesis_engine.audit.event_log import AuditEvent

_NESTED_VIEWS = (
    "retrieval_doc_bundle",
    "retrieval_excerpt_bundle",
    "retrieval_basket_promotion_bundle",
)
_RUN_FIELDS = ("result_fingerprint", "query_fingerprint")
_BODY_FIELDS = ("retrieval_evidence", "retrieval_provenance")
_FTS_FIELD = "fts_match_query_fingerprint"
_BODY_REFERENCE = "source_body_fingerprint"
_MEMBER_REFERENCE = "source_member_fingerprint"
_COMPACT_SOURCE_VERSION_FIELD = "compact_source_version"
_WIRE_FIELDS = {_COMPACT_SOURCE_VERSION_FIELD, "audit_ref", "source", "bodies", "source_bundle_fingerprint"}
_EVIDENCE_FINGERPRINT = "retrieval_evidence_fingerprint"


@dataclass(frozen=True)
class _SourceReference:
    fingerprint: str


def _body_fingerprint(body: dict[str, object] | list[object]) -> str:
    # A reference preserves the detailed view's key order as well as its values.
    ordered = json.dumps(body, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(ordered.encode("utf-8")).hexdigest()


def _map_source_members(
    source: dict[str, object],
    project: Callable[[str, object, dict[str, object]], object],
) -> dict[str, object]:
    return {
        key: (
            {field: project(field, body, value) for field, body in value.items()}
            if key in _NESTED_VIEWS and isinstance(value, dict)
            else project(key, value, source)
        )
        for key, value in source.items()
    }


def _matches_run(source: dict[str, object], view: dict[str, object]) -> bool:
    return all(
        isinstance(source.get(key), str) and view.get(key) == source[key]
        for key in _RUN_FIELDS
    ) and (_FTS_FIELD not in view or view[_FTS_FIELD] == source.get(_FTS_FIELD))


class _VerifiedLiveSource:
    def __init__(self, source: dict[str, object]) -> None:
        self._source = source
        self.fingerprint = stable_fingerprint(source)
        source["source_bundle_fingerprint"] = self.fingerprint

    def run_claim(self, field: str) -> object:
        return self._source.get(field)

    def detailed(self) -> dict[str, object]:
        return {key: copy.deepcopy(value) for key, value in self._source.items()}


def _verify_source_references(
    source: dict[str, object], objects: dict[tuple[str, str], dict[str, object]],
) -> _VerifiedLiveSource:
    verified: dict[tuple[str, str], dict[str, object]] = {}

    def resolve(field: str, value: object, view: dict[str, object]) -> object:
        if not isinstance(value, _SourceReference):
            return value
        if field not in _BODY_FIELDS or source.get(field) != value or not _matches_run(source, view):
            raise ValueError("invalid live source reference")
        key = (field, value.fingerprint)
        if key not in verified:
            body = objects.get(key)
            if (
                not isinstance(body, dict)
                or not _matches_run(source, body)
                or _body_fingerprint(body) != value.fingerprint
            ):
                raise ValueError("invalid live source body")
            verified[key] = body
        return verified[key]

    result = _map_source_members(source, resolve)
    if verified.keys() != objects.keys():
        raise ValueError("unreferenced live source body")
    return _VerifiedLiveSource(result)


class _LiveSourceBackingV1:
    """Keep exact same-run bodies by fingerprint until a detailed view is requested.

    This is a private handoff of freshly built source views. The public source
    still carries detached bodies and a digest of its established logical shape.
    """

    def __init__(
        self,
        source: dict[str, object],
        *,
        audit_ref: str,
        equivalent: Callable[[object, object], bool],
    ) -> None:
        self.format_version = 1
        self._audit_ref = audit_ref
        self._source = source
        self._objects: dict[tuple[str, str], dict[str, object]] = {}
        for field in _BODY_FIELDS:
            owner = source.get(field)
            if not isinstance(owner, dict) or not _matches_run(source, owner):
                continue
            matching = [
                view
                for key in _NESTED_VIEWS
                if isinstance(view := source.get(key), dict)
                and _matches_run(source, view)
                and equivalent(owner, view.get(field))
            ]
            if not matching:
                continue
            body = copy.deepcopy(owner)
            reference = _SourceReference(_body_fingerprint(body))
            self._objects[field, reference.fingerprint] = body
            source[field] = reference
            for view in matching:
                view[field] = reference

    def verify(
        self,
        *,
        audit_ref: str,
        result_fingerprint: str,
        diagnostics: dict[str, object],
    ) -> _VerifiedLiveSource:
        if type(self.format_version) is not int or self.format_version != 1:
            raise ValueError("unsupported live source backing version")
        if (
            self._audit_ref != audit_ref
            or self._source.get("result_fingerprint") != result_fingerprint
            or self._source.get("query_fingerprint") != diagnostics.get("query_fingerprint")
            or self._source.get(_FTS_FIELD) != diagnostics.get(_FTS_FIELD)
        ):
            raise ValueError("live source backing belongs to a different retrieval run")

        return _verify_source_references(self._source, self._objects)

    def compact(
        self, *, audit_ref: str, result_fingerprint: str, diagnostics: dict[str, object],
        format_version: int,
    ) -> dict[str, object]:
        if type(format_version) is not int or format_version not in (1, 2, 3, 4, 5):
            raise ValueError("unsupported compact retrieval source version")
        verified = self.verify(audit_ref=audit_ref, result_fingerprint=result_fingerprint, diagnostics=diagnostics)
        source = _map_source_members(self._source, lambda _field, value, _view: (
            {_BODY_REFERENCE: value.fingerprint} if isinstance(value, _SourceReference) else value
        ))
        bodies: dict[str, object] = {field: body for (field, _digest), body in self._objects.items()}
        source, bodies = copy.deepcopy((source, bodies))
        if format_version >= 2:
            _project_compact_candidate_evidence(source, bodies, encode=True)
        if format_version >= 3:
            _project_compact_source_members(source, bodies, encode=True)
        if format_version >= 4:
            evidence = bodies.get("retrieval_evidence")
            fingerprint = source.get(_EVIDENCE_FINGERPRINT)
            if not isinstance(evidence, dict) or not isinstance(fingerprint, str):
                raise ValueError("compact collection requires audit evidence")
            _verify_compact_collection_evidence(source, evidence, fingerprint)
            _project_compact_source_collections(source, bodies, encode=True)
        if format_version == 5:
            from exegesis_engine.retrieval.compact_projection import _project_compact_audit_collections

            _project_compact_audit_collections(source, bodies, encode=True)
        return {
            _COMPACT_SOURCE_VERSION_FIELD: format_version,
            "audit_ref": audit_ref,
            "source": source,
            "bodies": bodies,
            "source_bundle_fingerprint": verified.fingerprint,
        }


def _project_compact_candidate_evidence(
    source: dict[str, object], bodies: dict[str, object], *, encode: bool,
) -> None:
    """Replace same-run candidate and lifecycle copies with citation references, or restore them."""
    from exegesis_engine.retrieval.payload_rebuild import _verified_citation_candidate_fields

    citation = source.get("retrieval_citation_bundle")
    if (
        not isinstance(citation, dict)
        or citation.get(_FTS_FIELD) != source.get(_FTS_FIELD)
        or not _matches_run(source, citation)
    ):
        raise ValueError("compact candidate evidence belongs to another retrieval run")
    claims = _verified_citation_candidate_fields(citation)
    if claims is None:
        raise ValueError("compact source requires verified candidate evidence")

    evidence = bodies.get("retrieval_evidence")
    promotion = source.get("retrieval_basket_promotion_bundle")
    if not isinstance(evidence, dict) or not isinstance(promotion, dict):
        raise ValueError("compact source requires candidate evidence slots")
    promotion_provenance = promotion.get("retrieval_provenance")
    for field, owners in (
        ("candidate_resolution", (evidence, promotion_provenance)),
        ("lifecycle_filter", (
            source.get("retrieval_manifest"), evidence.get("retrieval_manifest"), promotion_provenance,
        )),
    ):
        body = claims[field]
        if not isinstance(body, dict):
            raise ValueError(f"missing compact source {field} evidence")
        fingerprint_field = f"{field}_fingerprint"
        reference = {fingerprint_field: claims[fingerprint_field]}
        ordered_digest = _body_fingerprint(body) if encode else None
        for owner in owners:
            if not isinstance(owner, dict):
                raise ValueError("compact source requires candidate evidence slots")
            value = owner.get(field)
            if encode:
                if not isinstance(value, dict) or _body_fingerprint(value) != ordered_digest:
                    raise ValueError(f"contradictory compact source {field}")
                owner[field] = reference.copy()
            else:
                if value != reference:
                    raise ValueError(f"invalid compact source {field} reference")
                owner[field] = copy.deepcopy(body)


def _project_compact_source_member(
    body: object, duplicate: dict[str, object], field: str,
    body_type: type[dict] | type[list], *, encode: bool,
) -> None:
    if not isinstance(body, body_type):
        raise ValueError(f"missing compact source member owner for {field}")
    reference = {_MEMBER_REFERENCE: _body_fingerprint(body)}
    other = duplicate.get(field)
    if encode:
        if not isinstance(other, body_type) or _body_fingerprint(other) != reference[_MEMBER_REFERENCE]:
            raise ValueError(f"contradictory compact source member {field}")
        duplicate[field] = reference
    else:
        if other != reference:
            raise ValueError(f"invalid compact source member reference {field}")
        duplicate[field] = copy.deepcopy(body)


def _project_compact_source_members(
    source: dict[str, object], bodies: dict[str, object], *, encode: bool,
) -> None:
    for field, view in (
        ("doc_hits", "retrieval_doc_bundle"),
        ("excerpt_hits", "retrieval_excerpt_bundle"),
        ("basket_item_add_kwargs", "retrieval_basket_promotion_bundle"),
    ):
        duplicate = source.get(view)
        if not isinstance(duplicate, dict):
            raise ValueError(f"missing compact source member view for {field}")
        _project_compact_source_member(source.get(field), duplicate, field, list, encode=encode)

    evidence = bodies.get("retrieval_evidence")
    if not isinstance(evidence, dict):
        raise ValueError("missing compact source member owner for retrieval_manifest")
    _project_compact_source_member(
        evidence.get("retrieval_manifest"), source, "retrieval_manifest", dict, encode=encode,
    )


def _project_compact_source_collections(
    source: dict[str, object], bodies: dict[str, object], *, encode: bool,
) -> None:
    """Share the ordered detail collections among their fixed same-run views."""
    from exegesis_engine.retrieval.payload import _basket_promotion_links_from_items

    query = source.get("query")
    if not isinstance(query, dict) or not isinstance(scope := query.get("scope"), str) or not scope:
        raise ValueError("compact collection requires a query scope")

    def run_view(value: object) -> dict[str, object]:
        if not isinstance(value, dict) or not _matches_run(source, value) or value.get("query_scope") != scope:
            raise ValueError("compact collection view belongs to a different retrieval run")
        return value

    citation = run_view(source.get("retrieval_citation_bundle"))
    doc = run_view(source.get("retrieval_doc_bundle"))
    excerpt = run_view(source.get("retrieval_excerpt_bundle"))
    promotion = run_view(source.get("retrieval_basket_promotion_bundle"))
    promotion_provenance = run_view(promotion.get("retrieval_provenance"))
    provenance = run_view(bodies.get("retrieval_provenance"))
    items = source.get("basket_promotion_items")
    links = source.get("basket_promotion_links")
    if (
        not isinstance(items, list) or not isinstance(links, list)
        or _body_fingerprint(_basket_promotion_links_from_items(items)) != _body_fingerprint(links)
    ):
        raise ValueError("compact collection links conflict with promotion items")

    for owner, field, aliases in (
        (source, "basket_promotion_items", (
            (citation, "basket_promotion_items"), (excerpt, "basket_promotion_items"),
            (promotion, "basket_promotion_items"), (promotion, "promotion_items"),
        )),
        (source, "basket_promotion_links", (
            (promotion, "basket_promotion_links"), (promotion_provenance, "basket_promotion_links"),
            (provenance, "basket_promotion_links"),
        )),
        (citation, "doc_citations", (
            (doc, "doc_citations"), (promotion_provenance, "doc_citations"),
            (provenance, "doc_citations"),
        )),
        (citation, "excerpt_citations", (
            (excerpt, "excerpt_citations"), (promotion_provenance, "excerpt_citations"),
            (provenance, "excerpt_citations"),
        )),
    ):
        body = owner.get(field)
        if not isinstance(body, list):
            raise ValueError(f"missing compact collection owner for {field}")
        if not body:
            # An empty collection carries no evidence, and a reference would be larger.
            if any(view.get(alias) != [] for view, alias in aliases):
                raise ValueError(f"contradictory empty compact collection {field}")
            continue
        digest = _body_fingerprint(body)
        for view, alias in aliases:
            other = view.get(alias)
            if encode:
                if not isinstance(other, list) or _body_fingerprint(other) != digest:
                    raise ValueError(f"contradictory compact collection {alias}")
                view[alias] = {_MEMBER_REFERENCE: digest}
            else:
                if other != {_MEMBER_REFERENCE: digest}:
                    raise ValueError(f"invalid compact collection reference {alias}")
                view[alias] = copy.deepcopy(body)


def _verify_compact_collection_evidence(
    source: dict[str, object], evidence: dict[str, object], fingerprint: str,
) -> None:
    """Bind the detailed projections to the separately authenticated audit body."""
    from exegesis_engine.retrieval.promotion import _with_promotion_item_fingerprint

    citation = source.get("retrieval_citation_bundle")
    if not isinstance(citation, dict):
        raise ValueError("missing compact collection citation view")

    # Audit citations carry additional internal claims. The public views use
    # the listed projections and keep the admitted row order.
    for field, audit_only in (
        ("doc_citations", {
            "source_type", _FTS_FIELD, "top_fts_match_query_fingerprint",
            "excerpt_ids", "excerpt_count", "matched_terms",
        }),
        ("excerpt_citations", {"source_type", "title_hint", "excerpt_text", "snippet", _FTS_FIELD}),
        ("basket_promotion_items", set()),
    ):
        detailed = (source if field == "basket_promotion_items" else citation).get(field)
        retained = evidence.get(field)
        if not isinstance(detailed, list) or not isinstance(retained, list) or len(detailed) != len(retained):
            raise ValueError(f"compact collection {field} conflicts with audit evidence")
        for row, audited in zip(detailed, retained, strict=True):
            if not isinstance(row, dict) or not isinstance(audited, dict):
                raise ValueError(f"malformed compact collection {field} evidence")
            if field == "basket_promotion_items":
                expected = _with_promotion_item_fingerprint({**audited, _EVIDENCE_FINGERPRINT: fingerprint})
            else:
                expected = {key: value for key, value in audited.items() if key not in audit_only}
            if stable_fingerprint(row) != stable_fingerprint(expected):
                raise ValueError(f"compact collection {field} conflicts with audit evidence")


def _read_compact_source(envelope: dict[str, object], audit_event: AuditEvent) -> _VerifiedLiveSource:
    from exegesis_engine.retrieval.payload_rebuild import _query_fingerprint_from_query_snapshot

    if not isinstance(envelope, dict) or envelope.keys() != _WIRE_FIELDS:
        raise ValueError("malformed compact retrieval source")
    version = envelope[_COMPACT_SOURCE_VERSION_FIELD]
    if type(version) is not int or version not in (1, 2, 3, 4, 5):
        raise ValueError("unsupported compact retrieval source version")
    source = envelope["source"]
    bodies = envelope["bodies"]
    if not isinstance(source, dict) or not isinstance(bodies, dict) or "source_bundle_fingerprint" in source:
        raise ValueError("malformed compact retrieval source")
    metadata = audit_event.metadata
    if (
        audit_event.name != "retrieval_executed"
        or not audit_event.event_id
        or audit_event.event_id != envelope["audit_ref"]
        or any(
            not isinstance(metadata.get(key), str) or not metadata[key] or metadata[key] != source.get(key)
            for key in (*_RUN_FIELDS, _FTS_FIELD)
        )
    ):
        raise ValueError("compact retrieval source belongs to a different audit run")
    query = source.get("query")
    if (
        not isinstance(query, dict) or not isinstance(scope := query.get("scope"), str) or not scope
        or not isinstance(query_text := query.get("query_text"), str)
        or _query_fingerprint_from_query_snapshot(query) != metadata["query_fingerprint"]
        or "query_scope" not in metadata
        or sanitize_audit_payload({"query_scope": scope}, event_type=audit_event.name).get("query_scope")
        != metadata["query_scope"]
        or hashlib.sha256(query_text.encode("utf-8")).hexdigest() != metadata.get("query_hash")
    ):
        raise ValueError("compact retrieval source has a contradictory audit query")

    if version == 5:
        from exegesis_engine.retrieval.compact_projection import _project_compact_audit_collections

        _project_compact_audit_collections(source, bodies, encode=False)
    if version >= 4:
        _project_compact_source_collections(source, bodies, encode=False)
    if version >= 3:
        _project_compact_source_members(source, bodies, encode=False)
    if version >= 2:
        _project_compact_candidate_evidence(source, bodies, encode=False)

    def unpack(_field: str, value: object, _view: dict[str, object]) -> object:
        if isinstance(value, dict) and _BODY_REFERENCE in value:
            fingerprint = value[_BODY_REFERENCE]
            if value.keys() != {_BODY_REFERENCE} or not isinstance(fingerprint, str):
                raise ValueError("malformed compact retrieval source reference")
            return _SourceReference(fingerprint)
        return value

    projected = _map_source_members(source, unpack)
    evidence_ref = projected.get("retrieval_evidence")
    if not isinstance(evidence_ref, _SourceReference):
        raise ValueError("compact retrieval source requires shared run evidence")
    views = [projected]
    for key in _NESTED_VIEWS:
        view = projected.get(key)
        if not isinstance(view, dict) or view.get("retrieval_evidence") != evidence_ref:
            raise ValueError("compact retrieval source requires shared run evidence")
        views.append(view)
    objects: dict[tuple[str, str], dict[str, object]] = {}
    for field, body in bodies.items():
        reference = projected.get(field)
        if field not in _BODY_FIELDS or not isinstance(reference, _SourceReference) or not isinstance(body, dict):
            raise ValueError("invalid compact retrieval source owner")
        objects[field, reference.fingerprint] = body
    verified = _verify_source_references(projected, objects)
    for view in views:
        if "query_scope" in view and view["query_scope"] != scope:
            raise ValueError("compact retrieval source has a contradictory query scope")
        provenance = view.get("retrieval_provenance")
        if isinstance(provenance, _SourceReference):
            provenance = objects["retrieval_provenance", provenance.fingerprint]
        if (
            not isinstance(provenance, dict) or provenance.get("query_scope") != scope
            or not _matches_run(projected, provenance)
        ):
            raise ValueError("compact retrieval source has contradictory provenance")
    evidence = verified.run_claim("retrieval_evidence")
    fingerprint = metadata.get(_EVIDENCE_FINGERPRINT)
    if (
        not isinstance(evidence, dict) or evidence.get("query_scope") != scope
        or evidence.get(_FTS_FIELD) != metadata[_FTS_FIELD]
        or not isinstance(fingerprint, str) or verified.run_claim(_EVIDENCE_FINGERPRINT) != fingerprint
        or evidence.get(_EVIDENCE_FINGERPRINT) != fingerprint
        or stable_fingerprint({key: value for key, value in evidence.items() if key != _EVIDENCE_FINGERPRINT})
        != fingerprint
    ):
        raise ValueError("compact retrieval source conflicts with audit evidence")
    if version >= 4:
        _verify_compact_collection_evidence(projected, evidence, fingerprint)
    if verified.fingerprint != envelope["source_bundle_fingerprint"]:
        raise ValueError("compact retrieval source fingerprint does not match")
    return verified


class CompactRetrievalReplay:
    """Use a versioned compact source with the existing detailed retrieval SDK builders.

    Supply the independently retrieved audit event for this search from the
    authorized project. The envelope may contain the same content as an
    explicit detailed source bundle and must stay within that project scope.
    """

    def __init__(self, envelope: dict[str, object], *, audit_event: AuditEvent) -> None:
        self._verified = _read_compact_source(copy.deepcopy(envelope), audit_event)

    def source_bundle(self) -> dict[str, object]:
        """Return detached detail verified against the independently supplied run."""
        return self._verified.detailed()
