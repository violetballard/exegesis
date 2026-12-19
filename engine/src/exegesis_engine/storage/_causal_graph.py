"""Pure rules shared by the trust store's document causal-graph readers.

The store reads a document's canonical mutation history four ways: the
event listing (``get_document_causal_events``), candidate discovery
(``_discover_document_mutation_candidates``), whole-DAG verification
(``verify_document_causal_dag``) and the version-DAG projection
(``get_document_version_dag``).  This module holds the parts of those readers
that need no database:

- ``canonical_event_ids_from_version_metadata``: the event ids a document's
  version metadata names, which seed discovery so a stripped or malformed
  canonical row is still found by id;
- ``causal_envelope_actor_identity_error``: the actor-identity rule (actor
  vocabulary, human pairing, human principal/device/sequence) that envelope
  admission, single-event verification and whole-DAG verification share;
- ``admit_dag_event_identity``: the graph-global identity rules whole-DAG
  verification applies once per event (operation-id uniqueness, the shared
  actor-identity rule, per-device sequence uniqueness);
- ``order_causal_events_for_display``: the deterministic topological order the
  event listing presents;
- ``CausalGraphScope``: what one reader call read about its target document
  (the resolved id, its version rows and its persisted causal head), read once
  per call on that call's connection and passed between the stages of that
  call only;
- ``filter_candidates_to_document_component``: candidate discovery's
  connected-component pass, which keeps label-only matches only when they
  connect to the document's versions;
- ``DiscoveredCausalCandidates`` and ``CausalEventEntry``: the typed shapes of
  discovery's result and of one listing entry;
- ``DocumentDagCheck`` and ``DocumentDagVerdict``: which whole-DAG
  verification check refused a document, and for which event.

None of these is an authentication verdict.  Envelope authentication stays in
``TrustStoreDB.verify_causal_envelope``; display order and ``is_resolved``
only describe what the listing found.

It is pure: no database, filesystem, environment or lock access.
"""

from __future__ import annotations

import heapq
import json
from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterable, Mapping, NamedTuple, TypedDict

from exegesis_engine.storage._audit_encoding import (
    CANONICAL_STORAGE_MUTATION_DISCRIMINATOR,
)


# Actor vocabulary a canonical mutation must declare for both actor_kind and
# origin_actor_kind.  A tuple keeps membership tests total for unhashable
# tampered values.
CAUSAL_ACTOR_KINDS = ("human", "model", "system", "import")

# Event-type prefixes of audit records that describe other subsystems.  A
# child found by candidate expansion with one of these types is skipped unless
# it claims the canonical mutation discriminator.
NON_MUTATION_EVENT_TYPE_PREFIXES = (
    "indexing_queue.",
    "segment_anchor.",
    "document_lineage.",
    "document_blocks.",
    "basket_lifecycle.",
    "support_bundle.",
    "notebook.",
    "instruction_message.",
    "action_instruction.",
    "device.",
    "project.",
    "workflow.",
    "a2ui.",
    "a2ui_",
    "model.",
    "model_run.",
    "retrieval.",
    "audit.",
)

# Payload fields that name a document exactly (not by label).
EXACT_DOCUMENT_ID_FIELDS = ("document_id", "doc_id", "target_id", "old_id", "new_id", "original_id")

# Version-metadata keys that may name the canonical event which wrote the
# version.
VERSION_METADATA_EVENT_ID_KEYS = (
    "event_id",
    "causal_event_id",
    "mutation_event_id",
    "write_event_id",
    "resulting_event_id",
)


def canonical_event_ids_from_version_metadata(ver_rows: Iterable[Any]) -> set[str]:
    """Return the event ids named by ``(version_id, metadata, ...)`` rows.

    Collects every non-empty, stripped string under
    ``VERSION_METADATA_EVENT_ID_KEYS`` and every entry of
    ``causal_parent_event_ids``.  Metadata may be a JSON string or a dict;
    malformed JSON or a non-dict value contributes nothing.
    """
    known_canonical_event_ids: set[str] = set()
    for v_row in ver_rows:
        if len(v_row) > 1 and v_row[1]:
            raw_vmeta = v_row[1]
            vmeta = None
            if isinstance(raw_vmeta, str):
                try:
                    vmeta = json.loads(raw_vmeta)
                except Exception:
                    vmeta = None
            elif isinstance(raw_vmeta, dict):
                vmeta = raw_vmeta
            if isinstance(vmeta, dict):
                for k in VERSION_METADATA_EVENT_ID_KEYS:
                    eid_val = vmeta.get(k)
                    if isinstance(eid_val, str) and eid_val.strip():
                        known_canonical_event_ids.add(eid_val.strip())
                p_ids = vmeta.get("causal_parent_event_ids")
                if isinstance(p_ids, (list, tuple, set)):
                    for pid in p_ids:
                        if isinstance(pid, str) and pid.strip():
                            known_canonical_event_ids.add(pid.strip())
    return known_canonical_event_ids


def causal_actor_kind_error(payload: Mapping[str, Any]) -> str | None:
    """Return why a causal envelope's actor kinds are invalid, or None.

    Both ``actor_kind`` and ``origin_actor_kind`` must be one of
    :data:`CAUSAL_ACTOR_KINDS`.  It is the first step of
    :func:`causal_envelope_actor_identity_error` and the whole actor rule of
    the single-envelope verifier's field repeat.
    """
    actor_kind = payload.get("actor_kind")
    if actor_kind not in CAUSAL_ACTOR_KINDS:
        return f"mutation payload missing or invalid actor_kind: {actor_kind!r}"
    origin_actor_kind = payload.get("origin_actor_kind")
    if origin_actor_kind not in CAUSAL_ACTOR_KINDS:
        return f"mutation payload missing or invalid origin_actor_kind: {origin_actor_kind!r}"
    return None


def causal_envelope_actor_identity_error(payload: Mapping[str, Any]) -> str | None:
    """Return why a causal envelope's actor identity is invalid, or None.

    Shared by envelope admission (which raises the message), single-event
    verification and whole-DAG verification (which fail closed).  Both actor
    kinds must be known (:func:`causal_actor_kind_error`).  A human on either
    side requires both sides human, plus an unpadded principal ID, an unpadded
    device instance ID and a positive integer (not bool) device sequence
    number.  Callers keep their own non-human, signature and authentication
    rules.
    """
    kind_error = causal_actor_kind_error(payload)
    if kind_error is not None:
        return kind_error
    actor_kind = payload.get("actor_kind")
    origin_actor_kind = payload.get("origin_actor_kind")
    if actor_kind != "human" and origin_actor_kind != "human":
        return None
    if actor_kind != "human" or origin_actor_kind != "human":
        return "human mutation requires both actor_kind and origin_actor_kind to be 'human'"
    principal_id = payload.get("author_principal_id")
    if not isinstance(principal_id, str) or not principal_id.strip() or principal_id != principal_id.strip():
        return "human mutation payload missing or invalid author_principal_id"
    dev_id = payload.get("device_instance_id")
    if not isinstance(dev_id, str) or not dev_id.strip() or dev_id != dev_id.strip():
        return "human mutation payload missing or invalid device_instance_id"
    sequence = payload.get("device_sequence_number")
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence <= 0:
        return "human mutation payload must contain a positive device_sequence_number"
    return None


def admit_dag_event_identity(
    pl: dict[str, Any],
    seen_operation_ids: set[str],
    seen_device_seqs: dict[str, set[int]],
) -> bool:
    """Admit one event's identity into a whole-DAG verification pass.

    ``seen_operation_ids`` and ``seen_device_seqs`` belong to one verification
    pass and are updated in place.  An operation ID is the idempotency
    identity of one mutation, so a second causal event reusing it would make
    replay ambiguous even if that event is otherwise correctly signed and
    hashed.  Returns False on the first violated rule; the caller treats any
    False as an invalid DAG, so state already recorded does not matter.
    """
    operation_id = pl.get("operation_id")
    if not isinstance(operation_id, str) or not operation_id.strip() or operation_id != operation_id.strip():
        return False
    if operation_id in seen_operation_ids:
        return False
    seen_operation_ids.add(operation_id)
    if causal_envelope_actor_identity_error(pl) is not None:
        return False
    dev_id = pl.get("device_instance_id")
    seq_num = pl.get("device_sequence_number")
    if dev_id and isinstance(seq_num, int) and not isinstance(seq_num, bool):
        if dev_id not in seen_device_seqs:
            seen_device_seqs[dev_id] = set()
        if seq_num in seen_device_seqs[dev_id]:
            return False
        seen_device_seqs[dev_id].add(seq_num)
    return True


def order_causal_events_for_display(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return listing entries in deterministic causal display order.

    Kahn's algorithm over parent edges that stay inside the listing; among
    ready entries the smallest ``(timestamp, event_id)`` comes first.  Entries
    left on a cycle follow in ``(timestamp, event_id)`` order.  Sentinel
    entries carry an empty payload and so have no edges.  The order is
    presentation only and says nothing about validity.
    """
    nodes = {e["event_id"]: e for e in events}
    in_deps = {
        eid: set(e["payload"].get("causal_parent_event_ids", [])) & set(nodes.keys())
        for eid, e in nodes.items()
    }
    children: dict[str, list[str]] = {eid: [] for eid in nodes}
    for eid, parents in in_deps.items():
        for p in parents:
            children[p].append(eid)

    ready = []
    for eid, deps in in_deps.items():
        if not deps:
            heapq.heappush(ready, (str(nodes[eid].get("timestamp") or ""), eid))

    ordered: list[dict[str, Any]] = []
    visited: set[str] = set()
    while ready:
        _, eid = heapq.heappop(ready)
        if eid in visited:
            continue
        visited.add(eid)
        ordered.append(nodes[eid])
        for child_id in children.get(eid, []):
            in_deps[child_id].discard(eid)
            if not in_deps[child_id] and child_id not in visited:
                heapq.heappush(
                    ready, (str(nodes[child_id].get("timestamp") or ""), child_id)
                )

    for eid in sorted(nodes, key=lambda x: (str(nodes[x].get("timestamp") or ""), x)):
        if eid not in visited:
            ordered.append(nodes[eid])
    return ordered


@dataclass(frozen=True)
class CausalGraphScope:
    """What one reader call read about the document it inspects.

    ``requested_id`` is the caller's cleaned identifier and ``target_id`` the
    document it resolved to.  ``version_rows`` are that document's
    ``(version_id, metadata)`` rows and ``head_rows`` its
    ``(causal_head_event_id,)`` rows, exactly as read.  A scope is read once
    per reader call on that call's connection, so every stage of the call sees
    the same image; it is never cached across calls or connections, and it
    authenticates nothing.  Each derived set is a fresh copy the caller may
    extend.
    """

    requested_id: str
    target_id: str
    version_rows: tuple[Any, ...]
    head_rows: tuple[Any, ...]

    def version_metadata_event_ids(self) -> set[str]:
        """Event ids the version metadata names (see the module docstring)."""
        return canonical_event_ids_from_version_metadata(self.version_rows)

    def known_version_ids(self) -> set[str]:
        """The non-empty version ids of the document, as strings."""
        return {str(v_row[0]) for v_row in self.version_rows if v_row[0]}

    def persisted_head_ids(self) -> set[str]:
        """The non-blank persisted causal head ids, stripped."""
        heads: set[str] = set()
        for h_row in self.head_rows:
            if h_row and h_row[0]:
                h_id = str(h_row[0]).strip()
                if h_id:
                    heads.add(h_id)
        return heads


class DiscoveredCausalCandidates(NamedTuple):
    """Candidate discovery's result; unpacks as ``(doc_exists, candidates, doc_identifiers)``.

    ``doc_exists`` says a documents or version row exists for the target.
    ``candidates`` are the rows that belong to the document DAG, sorted by
    ``(audit_sequence, timestamp, event_id)``; sentinel entries carry an
    ``anomaly``.  ``doc_identifiers`` are every id and label the document has
    held.  None of it is a verdict: whole-DAG verification decides.
    """

    doc_exists: bool
    candidates: list[dict[str, Any]]
    doc_identifiers: set[str]


class CausalEventEntry(TypedDict, total=False):
    """One entry of the event listing or of candidate discovery.

    Well-formed entries carry the decoded ``payload``; sentinel entries carry
    an empty payload, an ``anomaly`` (``malformed_causal_event_json`` or
    ``deleted_or_missing_causal_head``) and, where the reader keeps it, the
    ``raw_payload``.  ``unresolved_parents`` and ``is_resolved`` describe what
    the listing found and are not an authentication verdict.
    """

    event_id: str
    event_type: Any
    timestamp: Any
    audit_sequence: Any
    payload: dict[str, Any]
    raw_payload: Any
    anomaly: str | None
    unresolved_parents: list[str]
    is_resolved: bool
    content: Any


def targets_exact_document(pl: Any, exact_doc_ids: set[str]) -> bool:
    """Whether a payload names one of ``exact_doc_ids`` in an exact-id field."""
    if not isinstance(pl, dict):
        return False
    for fld in EXACT_DOCUMENT_ID_FIELDS:
        val = pl.get(fld)
        if isinstance(val, str) and val.strip() in exact_doc_ids:
            return True
    return False


def filter_candidates_to_document_component(
    raw_candidates_map: Mapping[str, dict[str, Any]],
    known_version_ids: set[str],
    known_canonical_event_ids: set[str],
    exact_doc_ids: set[str],
) -> list[dict[str, Any]]:
    """Keep the discovered candidates that belong to the document DAG.

    With no known versions every candidate is kept.  Otherwise a candidate is
    kept when it bears a known version, is connected (as an ancestor or a
    descendant, through candidates only) to one that does, has no dict
    payload, carries an anomaly, is named by version metadata or the persisted
    head, or is an exact-document canonical mutation.  Exact-document
    mutations stay so they fail closed even when disconnected; only ambiguous
    label-only matches are filtered, which keeps label-reuse isolation.  The
    result's order is unspecified; the caller sorts it.
    """
    if not known_version_ids:
        return list(raw_candidates_map.values())

    version_bearing_ids = set()
    for eid, c in raw_candidates_map.items():
        pl = c["payload"]
        if isinstance(pl, dict):
            v1 = str(pl.get("version_id") or "")
            v2 = str(pl.get("resulting_version_id") or "")
            if v1 in known_version_ids or v2 in known_version_ids:
                version_bearing_ids.add(eid)

    connected_ids = set(version_bearing_ids)
    # Expand along parents and children within raw_candidates_map: a
    # candidate joins when it is a parent or a child of a connected
    # candidate.  Parent links to events outside the map are ignored.
    parents_by_id: dict[str, set[str]] = {}
    children_by_id: dict[str, set[str]] = {}
    for eid, c in raw_candidates_map.items():
        pl = c["payload"]
        if isinstance(pl, dict):
            parents = {str(x) for x in pl.get("causal_parent_event_ids", [])}
            parents_by_id[eid] = parents
            for parent_id in parents:
                children_by_id.setdefault(parent_id, set()).add(eid)
    frontier = list(connected_ids)
    while frontier:
        linked_id = frontier.pop()
        for neighbour_id in (
            parents_by_id.get(linked_id, set()) | children_by_id.get(linked_id, set())
        ):
            if neighbour_id in raw_candidates_map and neighbour_id not in connected_ids:
                connected_ids.add(neighbour_id)
                frontier.append(neighbour_id)

    for eid, c in raw_candidates_map.items():
        if not isinstance(c.get("payload"), dict) or bool(c.get("anomaly")) or eid in known_canonical_event_ids:
            connected_ids.add(eid)
        elif (
            targets_exact_document(c.get("payload"), exact_doc_ids)
            and c["payload"].get(CANONICAL_STORAGE_MUTATION_DISCRIMINATOR) is True
        ):
            connected_ids.add(eid)

    return [raw_candidates_map[eid] for eid in connected_ids]


class DocumentDagCheck(str, Enum):
    """The whole-DAG verification check that refused a document."""

    INVALID_REQUEST = "invalid_request"
    NO_EVIDENCE = "no_evidence"
    CANDIDATE_PAYLOAD = "candidate_payload"
    CANDIDATE_DISCRIMINATOR = "candidate_discriminator"
    CANDIDATE_EVENT_TYPE = "candidate_event_type"
    CANDIDATE_ENVELOPE = "candidate_envelope"
    CANDIDATE_PROJECT = "candidate_project"
    CANDIDATE_DOCUMENT = "candidate_document"
    CANDIDATE_IDENTITY = "candidate_identity"
    PARENT_MISSING = "parent_missing"
    PARENT_EVENT_TYPE = "parent_event_type"
    PARENT_PAYLOAD = "parent_payload"
    PARENT_DISCRIMINATOR = "parent_discriminator"
    PARENT_ENVELOPE = "parent_envelope"
    PARENT_PROJECT = "parent_project"
    PARENT_DOCUMENT = "parent_document"
    PARENT_IDENTITY = "parent_identity"
    PARENT_HASH = "parent_hash"
    CYCLE = "cycle"
    UNKNOWN_VERSION = "unknown_version"
    VERSION_CONTENT_HASH = "version_content_hash"
    VERSIONS_WITHOUT_ROWS = "versions_without_rows"
    UNACCOUNTED_VERSION = "unaccounted_version"
    DISCONNECTED_CANDIDATE = "disconnected_candidate"
    NO_HEAD = "no_head"
    PERSISTED_HEAD = "persisted_head"
    LIFECYCLE_STATE = "lifecycle_state"
    RENAME_LABEL = "rename_label"
    HEAD_VERSION_UNKNOWN = "head_version_unknown"
    HEAD_CONTENT = "head_content"
    HEAD_CONTENT_HASH = "head_content_hash"
    EXCEPTION = "exception"


@dataclass(frozen=True)
class DocumentDagVerdict:
    """Outcome of whole-DAG verification for one document.

    ``check`` is None when nothing refused.  A refusal names the first check
    that failed and, where one is involved, the candidate event
    (``event_id``) and the parent it declares (``parent_event_id``).  The
    verdict carries no rule of its own: it reports what the boolean
    verification decided, and it stays per call.
    """

    check: DocumentDagCheck | None = None
    event_id: str | None = None
    parent_event_id: str | None = None

    @property
    def valid(self) -> bool:
        return self.check is None
