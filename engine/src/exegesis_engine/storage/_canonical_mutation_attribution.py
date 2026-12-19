"""Attribution records for canonical document mutations, and their lookup rules.

When ``TrustStoreDB._insert_audit_event`` stores a canonical document
mutation it hands the same facts to two process-local consumers: the open
``capture_document_mutation`` receipts and the attribution cache that
``latest_canonical_document_mutation`` reads first.  When the cache misses,
that lookup falls back to the newest persisted row.  This module holds the
pure parts of all three, so the receipt, the cache entry and the persisted
fallback are built from one record type and one document-key vocabulary:

==========================  ==================================================
rule                        what it decides
==========================  ==================================================
:data:`ATTRIBUTION_KEYS`    which payload fields an observer may borrow.
                            Signatures and key material are not among them;
                            observers link to the signed row by event id.
:class:`CanonicalMutation-  one mutation's event id, type, document id and
Record`                     borrowed attribution.  ``from_sealed_payload``
                            takes the document id from ``document_id`` then
                            ``doc_id``; ``from_persisted_payload`` also
                            accepts the alias fields and finally the
                            requested id.  ``to_entry`` gives the dict shape
                            that receipts, cache entries and the public
                            return value have always had.
:func:`cache_document_keys` the document keys a freshly stored mutation is
                            cached under: its document id, then each
                            non-blank alias field, in that order.
:func:`entry_names_          whether a cached or persisted record belongs to
document`                   the requested document.  Any one of four id
                            pairings of the record's document id with the
                            requested id is enough.  Alias fields only find
                            candidates: an alias that does not resolve to
                            the record's document is refused.
:func:`persisted_lookup_    the fallback query: the newest row by ``rowid``
statement`                  (insertion order in this store image, not causal
                            order) whose document id or any alias field equals
                            the requested or the resolved id.
==========================  ==================================================

:class:`PublicationFrame` is the undo record a rollback owner keeps for the
two process-local publications (cache and receipts); the store opens and
restores frames, this module only defines what one holds.

Nothing here reads the database, the project key or process state.  The
record is a hint for observers: neither a cache hit nor the persisted
fallback verifies the signature, the MAC or the causal chain.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from exegesis_engine.storage._store_vocabulary import coerce_str

__all__ = [
    "ATTRIBUTION_KEYS",
    "CanonicalMutationRecord",
    "DOCUMENT_ALIAS_KEYS",
    "PERSISTED_DOCUMENT_KEYS",
    "PublicationFrame",
    "cache_document_keys",
    "entry_names_document",
    "persisted_lookup_params",
    "persisted_lookup_statement",
]

# Signature and public-key material stay on the canonical event only; observers
# link to it by event id instead of restating unsigned copies.
ATTRIBUTION_KEYS = (
    "origin_actor_kind",
    "actor_kind",
    "content_origin_actor",
    "author_principal_id",
    "device_instance_id",
    "authorization_id",
    "device_authorization_id",
    "device_sequence_number",
    "initiated_by",
    "decision_actor",
    "committed_by",
)

# Payload fields that name a document other than by its canonical id: the
# pre-rename id, a lifecycle target, an internal id and a trash id.
DOCUMENT_ALIAS_KEYS = ("original_id", "target_id", "internal_id", "trash_id")

# Every payload field the persisted fallback matches, in the order its
# document id is taken from a matched row.
PERSISTED_DOCUMENT_KEYS = ("document_id", "doc_id") + DOCUMENT_ALIAS_KEYS


@dataclass(frozen=True)
class CanonicalMutationRecord:
    """The observer-facing facts of one stored canonical mutation."""

    event_id: str
    event_type: str
    document_id: str
    attribution: tuple[tuple[str, Any], ...]

    @classmethod
    def from_sealed_payload(
        cls,
        event_id: str,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> "CanonicalMutationRecord":
        """Record a mutation the store has just stored from its own payload."""
        doc_id = payload.get("document_id") or payload.get("doc_id")
        return cls(
            event_id=event_id,
            event_type=event_type,
            document_id=coerce_str(doc_id).strip() if doc_id is not None else "",
            attribution=_borrowed_attribution(payload),
        )

    @classmethod
    def from_persisted_payload(
        cls,
        event_id: Any,
        event_type: Any,
        payload: Mapping[str, Any],
        requested_document_id: str,
    ) -> "CanonicalMutationRecord":
        """Record a persisted row found by the fallback lookup.

        The document id is the first truthy field of
        :data:`PERSISTED_DOCUMENT_KEYS`, else the id the caller asked for.
        """
        matched = None
        for key in PERSISTED_DOCUMENT_KEYS:
            matched = payload.get(key)
            if matched:
                break
        return cls(
            event_id=event_id,
            event_type=event_type,
            document_id=str(matched or requested_document_id),
            attribution=_borrowed_attribution(payload),
        )

    def to_entry(self) -> dict[str, Any]:
        """The dict shape of a receipt, a cache entry and the public result."""
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "document_id": self.document_id,
            "attribution": dict(self.attribution),
        }


@dataclass
class PublicationFrame:
    """What one rollback owner must take back if it rolls back.

    The connection identifies the transaction or savepoint, including writes
    from a second store instance that joined it. Each cache and receipt is
    recorded once, just before its first modification under this frame.
    """

    connection: object
    cache_undo: dict[int, tuple[dict[Any, Any], dict[Any, Any]]] = field(default_factory=dict)
    receipt_undo: list[tuple[dict[str, Any], dict[str, Any]]] = field(default_factory=list)

    def note_cache(self, cache: dict[Any, Any]) -> None:
        if id(cache) not in self.cache_undo:
            self.cache_undo[id(cache)] = (cache, dict(cache))

    def note_receipt(self, receipt: dict[str, Any]) -> None:
        if not any(noted is receipt for noted, _ in self.receipt_undo):
            self.receipt_undo.append((receipt, dict(receipt)))

    def restore(self) -> None:
        for cache, previous in self.cache_undo.values():
            cache.clear()
            cache.update(previous)
        for receipt, previous in reversed(self.receipt_undo):
            receipt.clear()
            receipt.update(previous)


def _borrowed_attribution(payload: Mapping[str, Any]) -> tuple[tuple[str, Any], ...]:
    return tuple((key, payload[key]) for key in ATTRIBUTION_KEYS if key in payload)


def cache_document_keys(document_id: str, payload: Mapping[str, Any]) -> tuple[str, ...]:
    """Document keys a stored mutation is cached under, in insertion order.

    A blank document id is not a key; each alias field counts only when it is
    a non-blank string, and is stripped.  A later key may repeat an earlier
    one; the cache simply stores the same entry again.
    """
    keys: list[str] = []
    if document_id:
        keys.append(document_id)
    for alias_key in DOCUMENT_ALIAS_KEYS:
        alias = payload.get(alias_key)
        if alias and isinstance(alias, str) and alias.strip():
            keys.append(alias.strip())
    return tuple(keys)


def entry_names_document(
    requested_id: str,
    resolved_requested_id: str,
    entry_document_id: str,
    resolved_entry_id: str,
) -> bool:
    """Whether a record's document is the requested one under any spelling.

    The resolved ids come from the store's exact-precedence resolver, or are
    the raw ids when resolution failed.  Any of the four pairings matching is
    enough.
    """
    return (
        resolved_requested_id == resolved_entry_id
        or requested_id == entry_document_id
        or requested_id == resolved_entry_id
        or resolved_requested_id == entry_document_id
    )


def persisted_lookup_statement(discriminator: str) -> str:
    """SQL for the newest persisted canonical row naming a document.

    Each field of :data:`PERSISTED_DOCUMENT_KEYS` is compared with the
    requested id and then the resolved id; :func:`persisted_lookup_params`
    binds them in the same order.
    """
    comparisons = "     OR ".join(
        f"json_extract(payload, '$.{key}') = ? OR json_extract(payload, '$.{key}') = ? "
        for key in PERSISTED_DOCUMENT_KEYS
    )
    return (
        "SELECT event_id, event_type, payload FROM audit_provenance "
        "WHERE event_type = ? "
        f"AND json_extract(payload, '$.{discriminator}') = 1 "
        f"AND ({comparisons[:-1]}) "
        "ORDER BY rowid DESC LIMIT 1"
    )


def persisted_lookup_params(
    event_type: str,
    requested_id: str,
    resolved_requested_id: str,
) -> tuple[str, ...]:
    """Bind values for :func:`persisted_lookup_statement`."""
    return (event_type,) + (requested_id, resolved_requested_id) * len(
        PERSISTED_DOCUMENT_KEYS
    )
