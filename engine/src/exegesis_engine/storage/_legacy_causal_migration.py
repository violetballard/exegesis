"""Pure rules of the predecessor causal-envelope migration.

Predecessor revisions persisted canonical document mutations without an
event hash, a hybrid logical timestamp (HLC) or causal parents.
``TrustStoreDB._migrate_legacy_canonical_mutation_causal_envelopes`` upgrades
those rows in place, once, into authenticated legacy causal roots.  It runs in
three stages, and this module holds the parts of each that need no database,
filesystem, key or clock:

1. parse and authenticate: ``parse_legacy_candidate_payload``,
   ``legacy_document_reference``, ``normalize_legacy_actor`` and
   ``legacy_device_sequence`` read one predecessor row.  The predecessor
   device signature itself is verified by the store, over the original,
   unmigrated signable bytes.
2. dependency planning: ``plan_legacy_migration_order`` turns the indexed
   candidates into one deterministic order that respects per-document version
   order and per-device sequence order, and refuses a cycle.
3. transaction application: ``advance_legacy_hlc``, ``legacy_operation``,
   ``legacy_operation_id``, ``legacy_content_hash``,
   ``resolve_legacy_ancestry``, ``legacy_resulting_version`` and
   ``rewrite_legacy_payload`` synthesize the envelope fields of one event.
   Sealing (the project-keyed migration attestation, the event hash and the
   system MAC), the SQL writes, validation and head publication stay in the
   store.

Both branches (the zero-candidate verification and the candidate
migration) end by heading still-unheaded documents through one store
resolver; ``UnheadedDocumentRefusal`` is what it reports when a document
does not verify.

This is compatibility evidence for records that predate the causal envelope.
It is deliberately separate from fresh envelope construction: nothing here
may be reused to build a new mutation, and a migrated envelope is marked
``legacy_migrated_root`` with the exact predecessor key set in
``legacy_unmigrated_keys`` so verification can rebuild the original signed
bytes.  Changing original-key membership, ordering, actor normalization or any
synthesized field changes the attestation bytes and can invalidate history.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

# Actor vocabulary accepted for actor_kind and origin_actor_kind.  An
# out-of-vocabulary actor_kind reads as "human" (so it must then carry a
# predecessor signature); an out-of-vocabulary origin falls back to the actor.
LEGACY_ACTOR_KINDS = ("human", "model", "system", "import")

# HLC wire form: 20-digit microseconds, colon, 10-digit counter.
_HLC_PATTERN = r"\d{20}:\d{10}"


# -- stage 1: parse and authenticate -------------------------------------


@dataclass(frozen=True)
class LegacyActor:
    """Normalized actor of one predecessor row."""

    actor_kind: str
    origin_actor_kind: str
    is_human: bool


@dataclass(frozen=True)
class LegacyCandidate:
    """One parsed, authenticated predecessor row awaiting migration.

    ``payload`` is the predecessor dict itself; the application stage
    rewrites it in place and persists that same object.
    """

    event_id: str
    event_type: str
    timestamp: str
    payload: dict[str, Any]
    audit_seq: int
    doc_id: str
    is_human: bool
    actor_kind: str
    origin_actor_kind: str
    auth_row: Any
    dev_id: str | None
    dev_seq: int | None


@dataclass
class LegacyCandidateIndex:
    """Candidates by event id, plus per-document and per-device event lists.

    Lists keep candidate-row order (audit sequence, then timestamp).
    """

    events_by_id: dict[str, LegacyCandidate] = field(default_factory=dict)
    doc_events: dict[str, list[str]] = field(default_factory=dict)
    device_events: dict[str, list[str]] = field(default_factory=dict)

    def add(self, candidate: LegacyCandidate) -> None:
        self.events_by_id[candidate.event_id] = candidate
        self.doc_events.setdefault(candidate.doc_id, []).append(candidate.event_id)
        if candidate.dev_id:
            self.device_events.setdefault(candidate.dev_id, []).append(candidate.event_id)


def parse_legacy_candidate_payload(clean_event_id: str, payload_raw: Any) -> dict[str, Any]:
    """Decode one candidate payload, raising ``ValueError`` unless it is a dict."""
    try:
        payload = json.loads(payload_raw) if isinstance(payload_raw, str) else dict(payload_raw)
    except Exception as exc:
        raise ValueError(f"malformed payload for legacy event '{clean_event_id}': {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"payload for legacy event '{clean_event_id}' is not a dict")
    return payload


def legacy_document_reference(payload: Mapping[str, Any]) -> str:
    """Return the predecessor's document reference (may be an alias), or ''."""
    return str(
        payload.get("document_id")
        or payload.get("doc_id")
        or payload.get("target_id")
        or ""
    ).strip()


def normalize_legacy_actor(
    payload: Mapping[str, Any], human_only_identity_fields: Iterable[str]
) -> LegacyActor:
    """Normalize the actor pair and decide whether the row claims a human.

    A row is human when either actor is human, any human-only identity field
    is present, or it carries a device signature.  The stricter reading wins:
    a human claim must then be backed by a verifiable predecessor signature.
    """
    actor_kind = str(payload.get("actor_kind") or "human").strip()
    origin_actor_kind = str(payload.get("origin_actor_kind") or actor_kind).strip()
    if actor_kind not in LEGACY_ACTOR_KINDS:
        actor_kind = "human"
    if origin_actor_kind not in LEGACY_ACTOR_KINDS:
        origin_actor_kind = actor_kind

    has_human_fields = any(payload.get(f) is not None for f in human_only_identity_fields)
    is_human = (
        actor_kind == "human"
        or origin_actor_kind == "human"
        or has_human_fields
        or payload.get("device_signature") is not None
    )
    return LegacyActor(actor_kind, origin_actor_kind, is_human)


def legacy_device_sequence(payload: Mapping[str, Any]) -> int:
    """Return the declared positive device sequence number, defaulting to 1."""
    seq_val = payload.get("device_sequence_number")
    return int(seq_val) if isinstance(seq_val, int) and seq_val > 0 else 1


# -- stage 2: dependency planning ------------------------------------------


def plan_legacy_migration_order(
    index: LegacyCandidateIndex,
    ver_seq_by_doc: Mapping[str, Mapping[str, int]],
) -> list[str]:
    """Return the order in which candidates are migrated.

    Edges: consecutive events of one document by (version sequence, audit
    sequence, device sequence, timestamp), then consecutive events of one
    device by (device sequence, audit sequence, timestamp).  An edge opposite
    a known same-device sequence order is never added.  Ready events are
    taken by (audit sequence, timestamp, event id).  Raises ``ValueError``
    when the edges form a cycle.
    """
    events_by_id = index.events_by_id
    adj: dict[str, set[str]] = {eid: set() for eid in events_by_id}
    in_degree: dict[str, int] = {eid: 0 for eid in events_by_id}

    def add_edge(u: str, v: str) -> None:
        if u != v and v not in adj[u]:
            # Never allow an edge opposite the known monotonic device sequence order
            dev_u = events_by_id[u].dev_id
            dev_v = events_by_id[v].dev_id
            seq_u = events_by_id[u].dev_seq
            seq_v = events_by_id[v].dev_seq
            if dev_u and dev_u == dev_v and seq_u is not None and seq_v is not None:
                if seq_u > seq_v:
                    return
            adj[u].add(v)
            in_degree[v] += 1

    # 1. Per-document causal order edges
    for doc_id, doc_eids in index.doc_events.items():
        ver_seq_map = ver_seq_by_doc[doc_id]

        def _doc_event_sort_key(eid: str) -> tuple[int, int, int, str]:
            item = events_by_id[eid]
            pl = item.payload
            v = pl.get("resulting_version_id") or pl.get("version_id") or pl.get("base_version_id")
            vseq = ver_seq_map.get(str(v).strip(), 0) if v else 0
            dev_seq = item.dev_seq if item.dev_seq is not None else 0
            return (vseq, item.audit_seq, dev_seq, item.timestamp)

        sorted_doc_eids = sorted(doc_eids, key=_doc_event_sort_key)
        for i in range(len(sorted_doc_eids) - 1):
            add_edge(sorted_doc_eids[i], sorted_doc_eids[i + 1])

    # 2. Global per-device sequence order edges
    for dev_id, dev_eids in index.device_events.items():
        dev_seq_eids = [eid for eid in dev_eids if events_by_id[eid].dev_seq is not None]
        dev_seq_eids.sort(
            key=lambda eid: (
                events_by_id[eid].dev_seq,
                events_by_id[eid].audit_seq,
                events_by_id[eid].timestamp,
            )
        )
        for i in range(len(dev_seq_eids) - 1):
            add_edge(dev_seq_eids[i], dev_seq_eids[i + 1])

    # Topological sort via priority queue preserving global audit sequence order
    pq: list[tuple[tuple[int, str, str], str]] = []
    for eid, deg in in_degree.items():
        if deg == 0:
            item = events_by_id[eid]
            heapq.heappush(pq, ((item.audit_seq, item.timestamp, eid), eid))

    ordered_event_ids: list[str] = []
    while pq:
        _, curr_eid = heapq.heappop(pq)
        ordered_event_ids.append(curr_eid)
        for neighbor in adj[curr_eid]:
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                nb_item = events_by_id[neighbor]
                heapq.heappush(
                    pq,
                    ((nb_item.audit_seq, nb_item.timestamp, neighbor), neighbor),
                )

    if len(ordered_event_ids) < len(events_by_id):
        raise ValueError(
            f"Cycle detected in legacy mutation causal/device ordering: "
            f"{len(events_by_id) - len(ordered_event_ids)} unresolvable events"
        )
    return ordered_event_ids


# -- stage 3: transaction application --------------------------------------


@dataclass(frozen=True)
class LegacyHlcClock:
    """Last HLC issued; ``phys == -1`` means nothing has been issued yet."""

    phys: int = -1
    counter: int = 0


def seed_legacy_hlc_clock(existing_hlc: object) -> LegacyHlcClock:
    """Seed from the store's greatest existing HLC string, if well formed."""
    if existing_hlc and isinstance(existing_hlc, str):
        ehlc = existing_hlc.strip()
        if re.fullmatch(_HLC_PATTERN, ehlc):
            return LegacyHlcClock(int(ehlc[:20]), int(ehlc[21:]))
    return LegacyHlcClock()


def advance_legacy_hlc(clock: LegacyHlcClock, parsed_dt: datetime) -> tuple[str, LegacyHlcClock]:
    """Issue the next HLC for an event at ``parsed_dt`` (timezone-aware).

    The physical part never moves backwards; equal or earlier time advances
    the counter, and a saturated counter carries into the physical part.
    """
    last_hlc_phys = clock.phys
    last_hlc_counter = clock.counter
    phys = int(parsed_dt.timestamp() * 1_000_000)
    if phys <= last_hlc_phys:
        phys = last_hlc_phys
        last_hlc_counter += 1
    else:
        last_hlc_phys = phys
        last_hlc_counter = 0

    if last_hlc_counter >= 9_999_999_999:
        last_hlc_phys += 1
        last_hlc_counter = 0
    row_hlc = f"{phys:020d}:{last_hlc_counter:010d}"
    return row_hlc, LegacyHlcClock(last_hlc_phys, last_hlc_counter)


@dataclass
class LegacyDocumentLineage:
    """Per-document lineage the application stage reads and advances.

    ``version_to_latest_event`` maps a version id to the latest migrated (or
    pre-existing head) event that produced it: ``(event_id, event_hash,
    version_id)``.  ``prev_event_hash`` and ``prev_resulting_version`` are
    tracked but read by nothing.
    """

    ver_seq: dict[str, int]
    ver_rows: list[Any]
    prev_event_id: str | None
    prev_event_hash: str | None
    prev_resulting_version: str | None
    version_to_latest_event: dict[str, tuple[str, str, str]]

    def advance(self, event_id: str, event_hash: str, res_v: Any) -> None:
        self.prev_event_id = event_id
        self.prev_event_hash = event_hash
        self.prev_resulting_version = str(res_v) if res_v is not None else None
        if res_v:
            self.version_to_latest_event[str(res_v)] = (event_id, event_hash, str(res_v))


@dataclass(frozen=True)
class LegacyAncestry:
    causal_parents: list[str]
    causal_hashes: dict[str, str]
    base_version_id: str | None
    parent_version_ids: list[str]


def legacy_unmigrated_keys(payload: Mapping[str, Any]) -> list[str]:
    """The predecessor key set the signature covered, captured before rewrite."""
    return sorted([k for k in payload.keys() if k != "device_signature"])


def legacy_operation(
    clean_event_type: str, payload: Mapping[str, Any], allowed_ops: frozenset[str]
) -> str:
    """Keep an allowed declared operation, else the event type's default."""
    op = str(payload.get("operation") or "").strip()
    if not op or op not in allowed_ops:
        if clean_event_type == "document.written":
            op = "write"
        elif clean_event_type == "document.renamed":
            op = "rename"
        elif clean_event_type == "document.trashed":
            op = "trash"
        elif clean_event_type == "document.restored":
            op = "restore"
        elif clean_event_type == "document.deleted":
            op = "logical_delete"
        elif clean_event_type == "document.permanently_deleted":
            op = "permanent_delete"
        else:
            op = "write"
    return op


def legacy_operation_id(payload: Mapping[str, Any], clean_event_id: str) -> str:
    """First declared operation id, falling back to the event id."""
    return str(
        payload.get("operation_id")
        or payload.get("write_operation_id")
        or payload.get("rename_operation_id")
        or payload.get("trash_operation_id")
        or payload.get("restore_operation_id")
        or payload.get("delete_operation_id")
        or clean_event_id
    ).strip()


def legacy_content_hash(payload: Mapping[str, Any]) -> str:
    """Declared content hash, or the SHA-256 of empty content."""
    c_hash = str(payload.get("content_hash") or "").strip()
    if not c_hash:
        c_hash = hashlib.sha256(b"").hexdigest()
    return c_hash


def resolve_legacy_ancestry(
    payload: Mapping[str, Any], lineage: LegacyDocumentLineage
) -> LegacyAncestry:
    """Bind a declared base version to the event that produced it.

    A declared base must resolve within the document.  Without one, the event
    is a root only while the document has no earlier event: row order never
    establishes a missing historical parent.
    """
    doc_ver_to_latest = lineage.version_to_latest_event
    req_base_v = payload.get("base_version_id")
    if req_base_v and str(req_base_v).strip() in doc_ver_to_latest:
        parent_eid, parent_ehash, parent_rv = doc_ver_to_latest[str(req_base_v).strip()]
        causal_parents = [parent_eid]
        causal_hashes = {parent_eid: parent_ehash}
        base_v = str(req_base_v).strip()
        p_vers = [base_v]
    elif req_base_v or lineage.prev_event_id is not None:
        # Row order cannot establish a missing historical parent.
        raise ValueError(
            "Legacy mutation ancestry requires a resolvable declared base_version_id"
        )
    else:
        causal_parents = []
        causal_hashes = {}
        base_v = str(req_base_v).strip() if req_base_v else None
        p_vers = [base_v] if base_v else []
    return LegacyAncestry(causal_parents, causal_hashes, base_v, p_vers)


def legacy_resulting_version(
    clean_event_type: str,
    payload: Mapping[str, Any],
    base_v: str | None,
    ver_rows: Sequence[Any],
) -> Any:
    """Writes and renames prefer their declared result; other types keep the base."""
    if clean_event_type == "document.written":
        res_v = payload.get("resulting_version_id") or payload.get("version_id") or base_v
    elif clean_event_type == "document.renamed":
        res_v = payload.get("resulting_version_id") or payload.get("version_id") or base_v
    else:
        res_v = base_v or payload.get("resulting_version_id") or payload.get("version_id")
    if not res_v and ver_rows:
        res_v = str(ver_rows[0][0])
    return res_v


def rewrite_legacy_payload(
    payload: dict[str, Any],
    candidate: LegacyCandidate,
    *,
    project_id: Any,
    op: str,
    op_id: str,
    c_hash: str,
    ancestry: LegacyAncestry,
    res_v: Any,
    row_hlc: str,
    orig_keys: list[str],
    causal_schema_version: str,
    signature_schema: str,
    system_auth_schema: str,
) -> None:
    """Write the synthesized causal-envelope fields into ``payload`` in place.

    Leaves the payload unsealed: any stale attestation, event hash and system
    MAC are removed, and the store seals it next.
    """
    clean_event_id = candidate.event_id
    clean_event_type = candidate.event_type
    doc_id = candidate.doc_id
    base_v = ancestry.base_version_id

    payload["event_id"] = clean_event_id
    payload["event_type"] = clean_event_type
    payload["timestamp"] = candidate.timestamp
    payload["project_id"] = project_id
    payload["document_id"] = doc_id
    payload["operation"] = op
    payload["operation_id"] = op_id
    if clean_event_type == "document.written":
        payload["write_operation_id"] = op_id
    elif clean_event_type == "document.renamed":
        payload["rename_operation_id"] = op_id
    elif clean_event_type == "document.trashed":
        payload["trash_operation_id"] = op_id
    elif clean_event_type == "document.restored":
        payload["restore_operation_id"] = op_id
    elif clean_event_type in ("document.deleted", "document.permanently_deleted"):
        payload["delete_operation_id"] = op_id
    payload["content_hash"] = c_hash
    payload["base_version_id"] = str(base_v) if base_v is not None else None
    payload["resulting_version_id"] = str(res_v) if res_v is not None else None
    payload["version_id"] = str(res_v) if res_v is not None else None
    payload["parent_version_ids"] = ancestry.parent_version_ids
    payload["causal_parent_event_ids"] = ancestry.causal_parents
    payload["causal_parent_hashes"] = ancestry.causal_hashes
    payload["causal_schema_version"] = causal_schema_version
    payload["schema_version"] = causal_schema_version
    payload["merge_policy"] = "default"
    payload["merge_policy_version"] = "v1"
    payload["hybrid_logical_timestamp"] = row_hlc
    payload["legacy_migrated_root"] = True
    payload["legacy_unmigrated_keys"] = orig_keys

    if clean_event_type == "document.renamed":
        payload["original_label"] = str(payload.get("original_label") or doc_id).strip()
        payload["new_label"] = str(payload.get("new_label") or doc_id).strip()
        payload["old_id"] = str(payload.get("old_id") or doc_id).strip()
        payload["new_id"] = str(payload.get("new_id") or doc_id).strip()

    if candidate.is_human:
        auth_row = candidate.auth_row
        assert auth_row is not None
        payload["actor_kind"] = "human"
        payload["origin_actor_kind"] = "human"
        payload["author_principal_id"] = auth_row[2]
        payload["device_instance_id"] = auth_row[3]
        payload["authorization_id"] = str(payload.get("authorization_id") or payload.get("device_authorization_id")).strip()
        payload["device_authorization_id"] = payload["authorization_id"]
        payload["public_key_fingerprint"] = auth_row[1]
        payload["device_sequence_number"] = candidate.dev_seq or 1
        payload["device_signature_schema"] = payload.get("device_signature_schema") or signature_schema
        payload.pop("system_auth_schema", None)
        payload.pop("system_auth_tag", None)
    else:
        payload["actor_kind"] = candidate.actor_kind
        payload["origin_actor_kind"] = candidate.origin_actor_kind
        payload["system_auth_schema"] = system_auth_schema

    payload.pop("legacy_migration_auth_tag", None)
    payload.pop("event_hash", None)
    payload.pop("system_auth_tag", None)


# -- both branches: unheaded-document resolution --------------------------


@dataclass(frozen=True)
class UnheadedDocumentRefusal:
    """A still-unheaded document whose last causal head or DAG did not verify.

    Both migration branches head the remaining unheaded documents the same
    way and stop at the first one that does not verify.  They report it with
    the same text, except that the candidate branch, which has just migrated
    rows inside its savepoint, adds ``after legacy migration``.  The branches
    differ in what they do with the refusal (the zero-candidate branch obeys
    ``raise_on_error``; the candidate branch always raises so its savepoint
    rolls back), so the store keeps that decision and this record only names
    the document and the head it would have published.
    """

    document_id: str
    candidate_head: str

    def message(self, *, after_legacy_migration: bool) -> str:
        text = (
            f"document '{self.document_id}' has invalid causal DAG or candidate head "
            f"'{self.candidate_head}'"
        )
        if after_legacy_migration:
            return text + " after legacy migration"
        return text
