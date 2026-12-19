"""Store integrity observations, their operator rendering and a support-safe summary.

``TrustStoreDB.check_basket_integrity`` keeps evidence, rendering and summary
in separate layers.  The store's readers (in ``_integrity_reads``)
run read-only SELECTs over one caller-owned connection and emit one
:class:`IntegrityObservation` per finding.  This module holds everything
after that point:

* :class:`IntegrityObservation` is the structured, source-aware finding: the
  record that carries the anomaly, the record it references, how a basket
  row's source document was bound (:data:`SOURCE_BINDINGS`), which basket
  identity scope the row lives in (:data:`IDENTITY_SCOPES`), and how a JSON
  column is malformed (:data:`MALFORMATIONS`).
* :data:`ANOMALY_SPECS` is the one anomaly taxonomy: record kind, referenced
  kind and description template per anomaly type.
* :func:`render_operator_anomaly` is the only place an observation becomes the
  public ``{basket_item_id, anomaly_type, description}`` dict.  That dict is
  an operator view, not support-safe output: the description embeds raw
  record and document IDs, persisted basket statuses and JSON parse errors.
* :func:`summarize_for_support` is the only support-safe projection: counts
  keyed by fixed vocabularies, with no IDs, statuses, metadata, parse-error
  text or decoded type names (:class:`IntegritySupportSummary`).

Source scopes, as the readers observe them today:

* a direct basket item is bound to its own ID (``"basket_item_id"``) and an
  excerpt item to its ``source_document_id`` metadata (``"source_document_id"``);
  unusable metadata never yields a guessed source, it falls back to the item
  ID;
* a retrieval-promotion row (``identity_scope == "retrieval_promotion"``) is
  checked by exactly the same rule.  A promotion row whose metadata names no
  source document is therefore compared against a document named by its
  ``retrieval:...`` item ID and normally reports ``missing_document``.  The
  observation records the scope so that case is distinguishable; whether it
  is a false positive is an integrity-policy question this module does not
  decide;
* the same item ID may exist in both scopes; each row yields its own
  observation, although the public dict reports only the shared item ID.

Severity: no anomaly type carries a severity and no caller ranks them.  The
diagnostic summary string lists the first five descriptions in scan order and
says "OK" only when there are none.  Observations are diagnostic evidence
only: they never repair, delete or rewrite a row, and an empty result (or an
all-zero summary) is not an authentication or integrity verdict for the
encrypted store.

It is pure: no database, filesystem, environment or lock access.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Iterable, Mapping, NamedTuple

SOURCE_BINDING_METADATA = "source_document_id"
SOURCE_BINDING_ITEM_ID = "basket_item_id"
SOURCE_BINDINGS: tuple[str, ...] = (SOURCE_BINDING_METADATA, SOURCE_BINDING_ITEM_ID)

# The two values the basket tables' CHECK constraint allows.  A persisted value
# outside this set is summarized as ``UNKNOWN_IDENTITY_SCOPE``, never echoed.
IDENTITY_SCOPES: tuple[str, ...] = ("standard", "retrieval_promotion")
UNKNOWN_IDENTITY_SCOPE = "unknown"

MALFORMATIONS: tuple[str, ...] = ("unparseable", "not_object", "missing_field", "field_not_string")


class AnomalySpec(NamedTuple):
    """Taxonomy row for one integrity anomaly type.

    ``description`` is a ``str.format`` template over ``record_id``,
    ``referenced_id``, ``basket_status`` and ``malformation`` (the rendered
    malformation phrase).
    """

    record_kind: str
    referenced_kind: str | None
    description: str


_MISSING_DOCUMENT_SUFFIX = "but it does not exist in the documents table."

ANOMALY_SPECS: Mapping[str, AnomalySpec] = MappingProxyType({
    "missing_document": AnomalySpec(
        "basket_item", "document",
        "Basket item tracks document '{referenced_id}' " + _MISSING_DOCUMENT_SUFFIX,
    ),
    "status_mismatch_trashed": AnomalySpec(
        "basket_item", "document",
        "Document '{referenced_id}' is trashed but basket status is '{basket_status}' instead of 'trashed'.",
    ),
    "status_mismatch_deleted": AnomalySpec(
        "basket_item", "document",
        "Document '{referenced_id}' is permanently deleted but basket status is "
        "'{basket_status}' instead of 'source_deleted'.",
    ),
    "status_mismatch_active_trashed": AnomalySpec(
        "basket_item", "document",
        "Document '{referenced_id}' is active/restored but basket status is 'trashed'.",
    ),
    "status_mismatch_active_deleted": AnomalySpec(
        "basket_item", "document",
        "Document '{referenced_id}' is active/restored but basket status is 'source_deleted'.",
    ),
    "superfluous_needs_review": AnomalySpec(
        "basket_item", "document",
        "Basket item status is 'needs_review' but document '{referenced_id}' has no segment anchors needing review.",
    ),
    "missing_needs_review_status": AnomalySpec(
        "basket_item", "document",
        "Document '{referenced_id}' has segment anchors needing review but basket status is "
        "'{basket_status}' instead of 'needs_review'.",
    ),
    "orphan_anchor": AnomalySpec(
        "segment_anchor", "document",
        "Segment anchor '{record_id}' references document '{referenced_id}' " + _MISSING_DOCUMENT_SUFFIX,
    ),
    "orphan_version": AnomalySpec(
        "document_version", "document",
        "Document version '{record_id}' references document '{referenced_id}' " + _MISSING_DOCUMENT_SUFFIX,
    ),
    "orphan_block": AnomalySpec(
        "document_block", "document",
        "Document block '{record_id}' references document '{referenced_id}' " + _MISSING_DOCUMENT_SUFFIX,
    ),
    "malformed_indexing_job": AnomalySpec(
        "indexing_job", None,
        "Indexing queue job '{record_id}' has a malformed payload: {malformation}.",
    ),
    "orphan_indexing_job": AnomalySpec(
        "indexing_job", "document",
        "Indexing queue job '{record_id}' references document '{referenced_id}' " + _MISSING_DOCUMENT_SUFFIX,
    ),
    "orphan_lifecycle_event": AnomalySpec(
        "basket_lifecycle_event", "document",
        "Basket lifecycle event '{record_id}' references document '{referenced_id}' "
        + _MISSING_DOCUMENT_SUFFIX,
    ),
    "orphan_support_bundle_source": AnomalySpec(
        "support_bundle_source", "support_bundle",
        "Support bundle source '{record_id}' references support bundle '{referenced_id}' "
        "but it does not exist in the support_bundles table.",
    ),
    "orphan_indexing_event": AnomalySpec(
        "indexing_queue_event", "indexing_job",
        "Indexing queue event '{record_id}' references indexing job '{referenced_id}' "
        "but it does not exist in the indexing_queue table.",
    ),
    "malformed_indexing_queue_event": AnomalySpec(
        "indexing_queue_event", None,
        "Indexing queue event '{record_id}' has a malformed payload: {malformation}.",
    ),
    "malformed_notebook_compaction": AnomalySpec(
        "notebook_compaction", None,
        "Notebook compaction '{record_id}' has a malformed metadata: {malformation}.",
    ),
    "malformed_audit_provenance": AnomalySpec(
        "audit_provenance_event", None,
        "Audit provenance event '{record_id}' has a malformed payload: {malformation}.",
    ),
})

RECORD_KINDS: tuple[str, ...] = tuple(dict.fromkeys(spec.record_kind for spec in ANOMALY_SPECS.values()))


class IntegrityObservation(NamedTuple):
    """One structured integrity finding, before any rendering or summary.

    ``subject_id`` is the value the public anomaly reports as
    ``basket_item_id``: the basket item for basket rows and lifecycle events,
    the missing parent for orphan rows, and ``None`` for malformed rows.
    ``record_id`` is the row that carries the anomaly and ``referenced_id``
    the row it points at (for basket rows, the resolved source document).
    ``source_binding`` says whether that document came from the row's
    ``source_document_id`` metadata or fell back to the basket item id, and
    ``identity_scope`` is the basket row's persisted identity scope; both are
    ``None`` for records that are not basket rows or lifecycle events.
    ``malformation`` is one of :data:`MALFORMATIONS` with
    ``malformation_detail`` holding the parse error, the decoded type name or
    the field name.
    """

    anomaly_type: str
    subject_id: Any
    record_id: Any
    referenced_id: Any = None
    source_binding: str | None = None
    basket_status: Any = None
    malformation: str | None = None
    malformation_detail: str | None = None
    identity_scope: Any = None

    @property
    def record_kind(self) -> str:
        return ANOMALY_SPECS[self.anomaly_type].record_kind

    @property
    def referenced_kind(self) -> str | None:
        return ANOMALY_SPECS[self.anomaly_type].referenced_kind


def malformation_phrase(malformation: str | None, detail: str | None) -> str:
    if malformation is None:
        return ""
    if malformation == "unparseable":
        return f"cannot parse as JSON ({detail})"
    if malformation == "not_object":
        return f"expected a JSON object but got {detail}"
    if malformation == "missing_field":
        return f"missing '{detail}' field"
    if malformation == "field_not_string":
        return f"'{detail}' must be a string"
    raise ValueError(f"unknown integrity malformation: {malformation!r}")


def render_operator_anomaly(observation: IntegrityObservation) -> dict[str, Any]:
    """Render one observation as the public ``check_basket_integrity`` dict."""
    spec = ANOMALY_SPECS[observation.anomaly_type]
    description = spec.description.format(
        record_id=observation.record_id,
        referenced_id=observation.referenced_id,
        basket_status=observation.basket_status,
        malformation=malformation_phrase(observation.malformation, observation.malformation_detail),
    )
    return {
        "basket_item_id": observation.subject_id,
        "anomaly_type": observation.anomaly_type,
        "description": description,
    }


class JsonObjectColumn(NamedTuple):
    """A JSON column decoded under the integrity scanner's object contract."""

    value: dict[str, Any] | None
    malformation: str | None
    detail: str | None


def classify_json_object_column(raw: object, column: str) -> JsonObjectColumn:
    try:
        if raw is None:
            raise ValueError(f"{column} is NULL")
        if not isinstance(raw, str):
            raise TypeError(f"{column} is of type {type(raw).__name__}, expected string")
        value = json.loads(raw)
    except Exception as e:
        return JsonObjectColumn(None, "unparseable", str(e))
    if not isinstance(value, dict):
        return JsonObjectColumn(None, "not_object", type(value).__name__)
    return JsonObjectColumn(value, None, None)


@dataclass(frozen=True)
class IntegritySupportSummary:
    """Content-free counts of integrity observations.

    Every mapping has a fixed key set taken from this module's vocabularies,
    in vocabulary order, with zero counts kept, so the shape never depends on
    store contents.  ``by_source_binding`` and ``by_identity_scope`` count
    only basket rows and lifecycle events; ``by_malformation`` counts only
    malformed rows.  No ID, persisted status, metadata value, parse-error text
    or decoded type name is carried.  The counts are not a severity ranking
    and an all-zero summary is not an integrity verdict.
    """

    anomaly_count: int
    by_anomaly_type: Mapping[str, int]
    by_record_kind: Mapping[str, int]
    by_source_binding: Mapping[str, int]
    by_identity_scope: Mapping[str, int]
    by_malformation: Mapping[str, int]

    def as_dict(self) -> dict[str, Any]:
        return {
            "anomaly_count": self.anomaly_count,
            "by_anomaly_type": dict(self.by_anomaly_type),
            "by_record_kind": dict(self.by_record_kind),
            "by_source_binding": dict(self.by_source_binding),
            "by_identity_scope": dict(self.by_identity_scope),
            "by_malformation": dict(self.by_malformation),
        }


def _zero_counts(keys: Iterable[str]) -> dict[str, int]:
    return {key: 0 for key in keys}


def summarize_for_support(observations: Iterable[IntegrityObservation]) -> IntegritySupportSummary:
    """Project observations to the support-safe summary.

    Raises ``KeyError`` for an anomaly type outside :data:`ANOMALY_SPECS` and
    ``ValueError`` for a source binding or malformation outside its
    vocabulary: those are scanner bugs, not store contents, and are never
    counted under an invented key.  A persisted identity scope outside
    :data:`IDENTITY_SCOPES` is store content and counts as
    :data:`UNKNOWN_IDENTITY_SCOPE`.
    """
    by_anomaly_type = _zero_counts(ANOMALY_SPECS)
    by_record_kind = _zero_counts(RECORD_KINDS)
    by_source_binding = _zero_counts(SOURCE_BINDINGS)
    by_identity_scope = _zero_counts((*IDENTITY_SCOPES, UNKNOWN_IDENTITY_SCOPE))
    by_malformation = _zero_counts(MALFORMATIONS)
    count = 0
    for observation in observations:
        spec = ANOMALY_SPECS[observation.anomaly_type]
        count += 1
        by_anomaly_type[observation.anomaly_type] += 1
        by_record_kind[spec.record_kind] += 1
        if observation.source_binding is not None:
            if observation.source_binding not in by_source_binding:
                raise ValueError("integrity observation has an unknown source binding")
            by_source_binding[observation.source_binding] += 1
            scope = observation.identity_scope
            by_identity_scope[scope if scope in IDENTITY_SCOPES else UNKNOWN_IDENTITY_SCOPE] += 1
        if observation.malformation is not None:
            if observation.malformation not in by_malformation:
                raise ValueError("integrity observation has an unknown malformation")
            by_malformation[observation.malformation] += 1
    return IntegritySupportSummary(
        anomaly_count=count,
        by_anomaly_type=MappingProxyType(by_anomaly_type),
        by_record_kind=MappingProxyType(by_record_kind),
        by_source_binding=MappingProxyType(by_source_binding),
        by_identity_scope=MappingProxyType(by_identity_scope),
        by_malformation=MappingProxyType(by_malformation),
    )
