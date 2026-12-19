"""Typed layer results and graph-traversal parent rules for causal envelopes.

``TrustStoreDB`` validates a canonical document-mutation event in layers (the
policy matrix above ``TrustStoreDB._validate_causal_envelope_structure`` names
each layer, its owner and its failure policy).  This module holds two things
those layers share and that need no database:

- the layer vocabulary (:class:`EnvelopeLayer`) and the typed verdicts the
  single-envelope verifier (:class:`SingleEnvelopeVerdict`) and the iterative
  graph traversal (:class:`GraphTraversalVerdict`) produce, so a refusal names
  the layer, the rule and the event that refused instead of collapsing into a
  bare ``False``;
- the graph-traversal parent layer: the per-edge rule
  (:func:`causal_parent_edge_rule`) and the version-ancestry rule
  (:func:`version_ancestry_rule`) the traversal applies to an event once every
  causal parent has itself verified.

Graph-traversal rules the store applies itself
----------------------------------------------

``memoized_refusal`` (an event already refused in the same memo; the original
reason is not re-derived), ``cycle`` (an event reached again on its own path,
or naming itself or an ancestor on the path as a parent),
``event_payload_unavailable`` (an expanded event lost its cached payload) and
``traversal_error`` (the catch-all: a read error or an incomparable value).

Graph-traversal parent rules, in the order they run
---------------------------------------------------

Per causal parent, in declared order (the store checks the first two before it
reads the parent payload, the rest are :func:`causal_parent_edge_rule`):

=====================================  =========================================
rule                                   refuses when
=====================================  =========================================
``parent_unverified``                  the parent is not memoized as verified
``missing_parent_hash``                ``causal_parent_hashes`` names no hash
                                       for the parent
``parent_payload_unavailable``         the parent row is absent, empty, not
                                       JSON or not a JSON object
``parent_hash_mismatch``               the parent's ``event_hash`` differs from
                                       the declared hash
``parent_project_mismatch``            the parent's ``project_id`` differs
``parent_document_mismatch``           none of the parent's ``document_id`` /
                                       ``doc_id`` / ``target_id`` equals the
                                       child's ``document_id``
``parent_hlc_not_earlier``             the parent HLC is not a string or the
                                       child HLC is not strictly later
``parent_device_sequence_not_earlier`` same device, both sequences are integers
                                       (not bools) and the child's is not
                                       strictly greater
=====================================  =========================================

Then once per event (:func:`version_ancestry_rule`):

=====================================  =========================================
rule                                   refuses when
=====================================  =========================================
``parent_version_ids_not_list``        ``parent_version_ids`` is not a list
``parent_version_ids_not_distinct``    an entry is not a non-blank string, or
                                       two entries strip to the same id
``version_ancestry_mismatch``          the declared parent versions differ from
                                       the parents' resulting versions
``merge_needs_two_parents``            a merge has fewer than two causal
                                       parents or declared parent versions
``non_merge_has_multiple_parents``     a non-merge has more than one of either
``root_declares_base``                 a root (no causal parent) declares a
                                       parent version or a ``base_version_id``
``base_version_mismatch``              a single-parent event's
                                       ``base_version_id`` is not the parent's
                                       resulting version
=====================================  =========================================

A legacy migrated root (``legacy_migrated_root is True``) is exempt from the
last five rules only: it still runs every edge rule and the two
``parent_version_ids`` shape rules.  Its root status was attested by the
legacy-attestation layer, not here.

These rules never authenticate anything and never read storage.  They compare
payload fields with ``==``/``<=`` exactly as the traversal always has, so a
non-string child HLC raises ``TypeError`` from the comparison; the traversal's
catch-all owns that, as it owns database read errors.

It is pure: no database, filesystem, environment, key or lock access.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Sequence


class EnvelopeLayer(str, Enum):
    """The validation layers of the envelope policy matrix, in run order."""

    ROW = "row"
    STRUCTURAL = "structural"
    LEGACY_ATTESTATION = "legacy_attestation"
    FIELD_REPEAT = "field_repeat"
    HASH_AND_CLOCK = "hash_and_clock"
    ACTOR_AUTHENTICATION = "actor_authentication"
    VERSION_BINDING = "version_binding"
    GRAPH_TRAVERSAL = "graph_traversal"


# Order the single-envelope verifier runs its layers in.  Graph traversal is
# never part of single-envelope verification.
SINGLE_ENVELOPE_LAYER_ORDER: tuple[EnvelopeLayer, ...] = (
    EnvelopeLayer.ROW,
    EnvelopeLayer.STRUCTURAL,
    EnvelopeLayer.LEGACY_ATTESTATION,
    EnvelopeLayer.FIELD_REPEAT,
    EnvelopeLayer.HASH_AND_CLOCK,
    EnvelopeLayer.ACTOR_AUTHENTICATION,
    EnvelopeLayer.VERSION_BINDING,
)


# Graph-traversal rules owned by the store (memo, cycle, read and catch-all).
TRAVERSAL_MEMOIZED_REFUSAL = "memoized_refusal"
TRAVERSAL_CYCLE = "cycle"
TRAVERSAL_ERROR = "traversal_error"
EVENT_PAYLOAD_UNAVAILABLE = "event_payload_unavailable"

# Per-edge parent rules, in run order.
PARENT_UNVERIFIED = "parent_unverified"
MISSING_PARENT_HASH = "missing_parent_hash"
PARENT_PAYLOAD_UNAVAILABLE = "parent_payload_unavailable"
PARENT_HASH_MISMATCH = "parent_hash_mismatch"
PARENT_PROJECT_MISMATCH = "parent_project_mismatch"
PARENT_DOCUMENT_MISMATCH = "parent_document_mismatch"
PARENT_HLC_NOT_EARLIER = "parent_hlc_not_earlier"
PARENT_DEVICE_SEQUENCE_NOT_EARLIER = "parent_device_sequence_not_earlier"

# Per-event version-ancestry rules, in run order.
PARENT_VERSION_IDS_NOT_LIST = "parent_version_ids_not_list"
PARENT_VERSION_IDS_NOT_DISTINCT = "parent_version_ids_not_distinct"
VERSION_ANCESTRY_MISMATCH = "version_ancestry_mismatch"
MERGE_NEEDS_TWO_PARENTS = "merge_needs_two_parents"
NON_MERGE_HAS_MULTIPLE_PARENTS = "non_merge_has_multiple_parents"
ROOT_DECLARES_BASE = "root_declares_base"
BASE_VERSION_MISMATCH = "base_version_mismatch"


@dataclass(frozen=True)
class SingleEnvelopeVerdict:
    """Outcome of verifying one event's envelope without its parents.

    ``failed_layer`` is ``None`` exactly when the envelope verified, and then
    ``payload`` is the decoded payload; a refusal never carries a payload.
    """

    event_id: str
    failed_layer: EnvelopeLayer | None
    payload: dict[str, Any] | None = None

    @property
    def valid(self) -> bool:
        return self.failed_layer is None

    def as_sentinel(self) -> tuple[bool, dict[str, Any] | None]:
        """The long-standing ``(valid, payload)`` sentinel shape."""
        if self.failed_layer is None:
            return True, self.payload
        return False, None


@dataclass(frozen=True)
class GraphTraversalVerdict:
    """Outcome of verifying one event and all its causal ancestors.

    A refusal names the event that refused (``failed_event_id``), the layer
    and, for the graph-traversal layer, the rule; ``parent_event_id`` is set
    for a per-edge rule.  A single-envelope refusal carries that layer and no
    rule.  ``memoized_refusal`` means an earlier verification in the same memo
    already refused that event; it does not re-derive the original reason.
    """

    target_event_id: str
    failed_layer: EnvelopeLayer | None = None
    rule: str | None = None
    failed_event_id: str | None = None
    parent_event_id: str | None = None

    @property
    def valid(self) -> bool:
        return self.failed_layer is None


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def causal_parent_edge_rule(
    child: Mapping[str, Any],
    parent: Mapping[str, Any],
    expected_parent_hash: Any,
) -> str | None:
    """Return the first per-edge rule a verified parent fails, or ``None``.

    ``expected_parent_hash`` is the child's declared hash for this parent; the
    store has already refused a missing one.  May raise ``TypeError`` when the
    child HLC is not comparable with a string (see the module docstring).
    """
    if parent.get("event_hash") != expected_parent_hash:
        return PARENT_HASH_MISMATCH
    if parent.get("project_id") != child.get("project_id"):
        return PARENT_PROJECT_MISMATCH
    child_document_id = child.get("document_id")
    if (
        parent.get("document_id") != child_document_id
        and parent.get("doc_id") != child_document_id
        and parent.get("target_id") != child_document_id
    ):
        return PARENT_DOCUMENT_MISMATCH
    parent_hlc = parent.get("hybrid_logical_timestamp")
    if not isinstance(parent_hlc, str) or child.get("hybrid_logical_timestamp") <= parent_hlc:
        return PARENT_HLC_NOT_EARLIER
    child_device = child.get("device_instance_id")
    parent_device = parent.get("device_instance_id")
    if child_device and parent_device and child_device == parent_device:
        child_sequence = child.get("device_sequence_number")
        parent_sequence = parent.get("device_sequence_number")
        if (
            _is_strict_int(child_sequence)
            and _is_strict_int(parent_sequence)
            and child_sequence <= parent_sequence
        ):
            return PARENT_DEVICE_SEQUENCE_NOT_EARLIER
    return None


def version_ancestry_rule(
    child: Mapping[str, Any],
    causal_parent_ids: Sequence[Any],
    parent_payloads: Mapping[str, Mapping[str, Any]],
) -> str | None:
    """Return the first version-ancestry rule the event fails, or ``None``.

    ``causal_parent_ids`` is the child's ``causal_parent_event_ids`` as stored;
    ``parent_payloads`` maps ``str(parent_id)`` to each parent's payload (a
    parent missing from it contributes no resulting version).
    """
    declared_list = child.get("parent_version_ids", [])
    if not isinstance(declared_list, list):
        return PARENT_VERSION_IDS_NOT_LIST
    declared = set(str(v).strip() for v in declared_list if isinstance(v, str) and v.strip())
    if len(declared) != len(declared_list):
        return PARENT_VERSION_IDS_NOT_DISTINCT

    parent_resulting: set[str] = set()
    for parent_id in causal_parent_ids:
        parent = parent_payloads.get(str(parent_id))
        if parent is not None:
            resulting = parent.get("resulting_version_id") or parent.get("version_id")
            if resulting and isinstance(resulting, str) and resulting.strip():
                parent_resulting.add(str(resulting).strip())

    if child.get("legacy_migrated_root") is True:
        return None
    if declared != parent_resulting:
        return VERSION_ANCESTRY_MISMATCH
    if child.get("operation") == "merge":
        if len(causal_parent_ids) < 2 or len(declared) < 2:
            return MERGE_NEEDS_TWO_PARENTS
    elif len(causal_parent_ids) > 1 or len(declared) > 1:
        return NON_MERGE_HAS_MULTIPLE_PARENTS
    if len(causal_parent_ids) == 0:
        if declared or child.get("base_version_id") is not None:
            return ROOT_DECLARES_BASE
    elif len(causal_parent_ids) == 1:
        if parent_resulting:
            expected_base = next(iter(parent_resulting))
            if child.get("base_version_id") != expected_base:
                return BASE_VERSION_MISMATCH
    return None
