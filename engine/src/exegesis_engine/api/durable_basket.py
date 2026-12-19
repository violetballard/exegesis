"""The durable basket rules of the application service.

These decide what a basket item is, whether a retrieval promotion is still
valid, what survives a restart and what may be used as context.
``ExegesisAppService`` takes these methods from ``DurableBasketMixin`` under
their existing names, so its basket actions, callers and tests reach them on the
service as before.  The methods read the service's ``state``,
``_project_store``, ``_audit_log`` and its two basket load flags, and call its
``_record_audit_event``.
"""
from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from typing import TYPE_CHECKING, Any

from exegesis_engine.state.models import BasketItem, BasketState
from exegesis_engine.storage import (
    CONTEXT_ELIGIBLE_BASKET_LIFECYCLE_STATUSES,
    CONTEXT_ELIGIBLE_DOCUMENT_DELETION_STATES,
)
from exegesis_engine.storage._label_chronology import parse_iso_timestamp
from exegesis_engine.workflow.metadata_keys import (
    DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY as _DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY,
)

if TYPE_CHECKING:
    from exegesis_engine.storage.project_store import ProjectStore
    from exegesis_engine.storage.sqlite_store import TrustStoreDB

# A basket promotion carries the retrieval identity, exact source references,
# lifecycle state and fingerprints that make the promotion auditable.  Those
# fields are persisted at the lifecycle-metadata root so existing lifecycle and
# support readers keep seeing them, and a second copy is kept under one
# namespaced envelope key so the presentation fields needed to rebuild a
# ``BasketItem`` after restart cannot be shadowed by a caller payload key.  The
# key names the envelope's reserved namespace; the envelope's own shape is
# versioned by ``schema_version`` below.
_DURABLE_BASKET_ITEM_ENVELOPE_KEY = "__exegesis_basket_item_v2__"
# Version 2 withholds document titles, presentation labels and matched query
# terms.  A version 1 record was written under the old rule and still carries
# them.  Renaming the key ignores such a record rather than rewriting it: it is
# never read back as a trustworthy link, but it is not purged on read either.
# The stale copy survives in ``basket_lifecycle.metadata`` until that item's
# next durable write replaces the row wholesale, and survives indefinitely in
# lifecycle-event history.  Both routes cross the support boundary as a
# presence flag only — ``basket_lifecycle`` is a content-free source kind — so
# what remains is retention hygiene, not an export leak.
_DURABLE_BASKET_ITEM_SCHEMA_VERSION = 2
# Document content a promotion payload can carry.  Excerpt bodies are the
# obvious case, but a document title, the presentation label derived from it and
# the matched query terms are research content too: lifecycle metadata is
# copied verbatim into ``basket_lifecycle.updated`` audit payloads, and key-based
# support redaction also recognizes these keys as sensitive (defense in depth).  Their
# durable digests are retained instead, so the link stays bound to the withheld
# values without persisting them.
_DURABLE_BASKET_ITEM_WITHHELD_PAYLOAD_KEYS = (
    "excerpt_text",
    "label",
    "matched_terms",
    "snippet",
    "title_hint",
)
# The embedded canonical source record repeats the document title, so it is
# reduced the same way.  Nested keys are named ``<field>.<key>`` in the
# envelope's withheld-key list.
_DURABLE_BASKET_ITEM_WITHHELD_SOURCE_RECORD_KEYS = ("title_hint",)
_DURABLE_BASKET_ITEM_SOURCE_RECORD_KEY = "doc_source_record"
_DURABLE_BASKET_ITEM_WITHHELD_KEY_NAMES = frozenset(
    _DURABLE_BASKET_ITEM_WITHHELD_PAYLOAD_KEYS
) | {
    f"{_DURABLE_BASKET_ITEM_SOURCE_RECORD_KEY}.{key}"
    for key in _DURABLE_BASKET_ITEM_WITHHELD_SOURCE_RECORD_KEYS
}
_DURABLE_PROMOTION_CAPTURED_VERSION_KEY = "captured_source_version_id"
# Retrieval names a document by its label; the store names it by its immutable
# row id, and the two differ once a document is renamed, moved, or created under
# the name of a permanently deleted one. Admission records the row the label
# named at capture time, and the durable record names its source by that row.
_DURABLE_PROMOTION_CAPTURED_DOCUMENT_KEY = "captured_source_document_id"
# Payload keys whose presence makes a basket item a retrieval promotion claim.
_RETRIEVAL_PROMOTION_CLAIM_KEYS = (
    "item_id",
    "basket_item_id",
    "basket_item_fingerprint",
    "promotion_item_fingerprint",
)
# Envelope keys a promotion's lifecycle row must share with the append-only
# event that anchors it.
_DURABLE_PROMOTION_ANCHORED_ENVELOPE_KEYS = (
    "schema_version",
    "item_type",
    "payload_persisted",
    "withheld_payload_keys",
    "withheld_payload_digests",
    "persisted_payload_fingerprint",
    "payload",
)
# Fields a durable promotion must hold as non-blank, unpadded strings.
_DURABLE_PROMOTION_REQUIRED_FIELDS = (
    "doc_id",
    "excerpt_id",
    "source_hash",
    "doc_fingerprint",
    "doc_identity_fingerprint",
    "doc_source_record_fingerprint",
    "excerpt_fingerprint",
    "excerpt_lookup_fingerprint",
    "excerpt_text_hash",
    "snippet_text_hash",
    "basket_item_fingerprint",
    "promotion_item_fingerprint",
    "query_fingerprint",
    "fts_match_query_fingerprint",
    "result_fingerprint",
)
# Fields the payload mirrors from its embedded source record, equal in type and
# value.  ``lifecycle_status`` is left out: the payload's copy is the live
# lifecycle row's status, overlaid on every load, while the record keeps
# retrieval's snapshot from promotion time.
_DURABLE_PROMOTION_SOURCE_MIRRORED_KEYS = (
    "doc_id",
    "doc_type",
    "source_type",
    "title_hint",
    "source_hash",
    "doc_fingerprint",
    "doc_identity_fingerprint",
    "source_strategy",
    "retrieval_source_strategy",
    "retrieval_backend",
    "retrieval_mode",
    "doc_version",
    "model_run_id",
    "accepted_model_run_id",
)
# The removed-source states.  The deletion states are the complement of the
# store's ``CONTEXT_ELIGIBLE_DOCUMENT_DELETION_STATES``; the lifecycle statuses
# are the complement of ``CONTEXT_ELIGIBLE_BASKET_LIFECYCLE_STATUSES`` less
# ``needs_review``, which holds a source for review rather than removing it.
# They are written here, not imported, because importing the store at module
# load is avoided; a unit test pins each one to the store's vocabularies so a
# new state cannot drift past them.  A removed source admits only an
# authenticated saved capture.
_REMOVED_SOURCE_DELETION_STATES = frozenset({"trashed", "permanently_deleted"})
_REMOVED_SOURCE_LIFECYCLE_STATUSES = frozenset({"trashed", "source_deleted"})
# What a manual item's ``source_status`` shows for a removed source.
_REMOVED_SOURCE_STATUS_BY_DELETION_STATE = {
    "trashed": "trashed",
    "permanently_deleted": "source_deleted",
}


@dataclasses.dataclass(frozen=True)
class _PromotionBasketBasis:
    """The authenticated membership and admitted offer identities seen by this session."""

    membership_digest: bytes
    fingerprints: dict[str, str]


def _promotion_membership_digest(membership: object) -> bytes:
    # Hash raw ordered membership, including unusable entries already present at load.
    return hashlib.sha256(json.dumps(membership, sort_keys=True).encode("ascii")).digest()


@dataclasses.dataclass(frozen=True)
class BasketSourceTarget:
    """Source identity and a snapshot of the client's display aliases."""

    document_id: str | None
    display_slug: str | None
    document_ids_by_slug: tuple[tuple[str, str], ...]


class DurableBasketMixin:
    """Basket item, promotion and restart rules of ``ExegesisAppService``."""

    def _basket_store(self, opening: ProjectStore | None) -> ProjectStore | None:
        """The opening a registered Basket action admitted, else the service's store."""
        return self._project_store if opening is None else opening

    @staticmethod
    def _durable_basket_item_metadata(item: BasketItem) -> dict[str, object]:
        """Lifecycle metadata that durably retains one item's promotion link.

        The promotion payload is what carries retrieval identity, exact source
        references, lifecycle state and fingerprints, so those fields are
        persisted whole rather than summarized.  Document content is not a
        reference: lifecycle metadata is copied verbatim into
        ``basket_lifecycle.updated`` audit payloads, and support redaction is
        keyed on source kind and key names, so neither an excerpt body nor a
        document title nor the terms a query matched is recognised as content
        there.  Every such value is withheld and carries a digest instead, so
        the durable link stays bound to it without persisting it.

        The retrieval-issued ``promotion_item_fingerprint`` is persisted exactly
        as retrieval minted it.  It anchors the promotion retrieval published;
        re-deriving it over the reduced payload would publish a value retrieval
        never issued under a name downstream readers match against.  The
        envelope's ``persisted_payload_fingerprint`` covers the reduced form.

        A payload that does not survive a JSON round trip is not durable;
        record that fact instead of persisting a half-written link that would
        read back as complete.
        """

        from exegesis_engine.retrieval.service import stable_fingerprint

        payload = dict(item.payload)
        try:
            persisted_payload = json.loads(json.dumps(payload, allow_nan=False))
        except (TypeError, ValueError):
            persisted_payload = None
        if persisted_payload != payload:
            persisted_payload = None

        if persisted_payload is None:
            raise ValueError(
                "basket item payload could not be durably persisted for promotion link"
            )

        withheld_values: dict[str, object] = {}
        for key in _DURABLE_BASKET_ITEM_WITHHELD_PAYLOAD_KEYS:
            if key in persisted_payload:
                withheld_values[key] = persisted_payload.pop(key)
        source_record = persisted_payload.get(_DURABLE_BASKET_ITEM_SOURCE_RECORD_KEY)
        if isinstance(source_record, dict):
            reduced_record = dict(source_record)
            for key in _DURABLE_BASKET_ITEM_WITHHELD_SOURCE_RECORD_KEYS:
                if key in reduced_record:
                    withheld_values[
                        f"{_DURABLE_BASKET_ITEM_SOURCE_RECORD_KEY}.{key}"
                    ] = reduced_record.pop(key)
            if reduced_record != source_record:
                persisted_payload[_DURABLE_BASKET_ITEM_SOURCE_RECORD_KEY] = reduced_record

        metadata: dict[str, object] = (
            DurableBasketMixin._durable_basket_metadata_root(persisted_payload)
        )
        envelope: dict[str, object] = {
            "schema_version": _DURABLE_BASKET_ITEM_SCHEMA_VERSION,
            "item_type": item.item_type,
            "payload_persisted": True,
            # Name what was deliberately left out so a reader can tell withheld
            # content from a promotion that never carried any, and keep one
            # digest per withheld value so the link is still checkable against
            # a live promotion without exporting the value itself.
            "withheld_payload_keys": sorted(withheld_values),
            "withheld_payload_digests": {
                key: stable_fingerprint(
                    {"key": key, "value": withheld_values[key]}
                )
                for key in sorted(withheld_values)
            },
            "payload": persisted_payload,
            "persisted_payload_fingerprint": (
                stable_fingerprint(persisted_payload)
            ),
        }
        metadata[_DURABLE_BASKET_ITEM_ENVELOPE_KEY] = envelope
        return metadata

    @staticmethod
    def _durable_basket_metadata_root(persisted_payload: dict[str, object]) -> dict[str, object]:
        """The metadata root that mirrors one persisted payload.

        Reconstruction cross-checks the root against the envelope to catch a
        record edited behind the store's back, so the mirror is derived in one
        place: a reader that rebuilt this rule by hand would reject the writer's
        own output as tampered wherever the two drifted.
        """

        root = dict(persisted_payload)
        # ``source_document_id`` is the key the trust store uses to follow a
        # basket item when its source document is trashed, restored or
        # permanently deleted.  Promotion payloads name the source as
        # ``doc_id``, so mirror it under the durable name.
        source_document_id = persisted_payload.get(_DURABLE_PROMOTION_CAPTURED_DOCUMENT_KEY)
        if not isinstance(source_document_id, str) or not source_document_id.strip():
            source_document_id = persisted_payload.get("doc_id")
        if isinstance(source_document_id, str) and source_document_id.strip():
            root["source_document_id"] = source_document_id
        return root

    def _basket_item_from_durable_metadata(
        self,
        item_id: str,
        metadata: dict[str, object],
        lifecycle_status: str,
        *,
        after_read: ExitStack | None = None,
        opening: ProjectStore | None = None,
    ) -> BasketItem | None:
        """Rebuild one basket item only from a coherent durable envelope."""

        envelope = metadata.get(_DURABLE_BASKET_ITEM_ENVELOPE_KEY)
        if not isinstance(envelope, dict) or envelope.get("schema_version") != _DURABLE_BASKET_ITEM_SCHEMA_VERSION:
            return None
        persisted_payload = envelope.get("payload")
        persisted_item_type = envelope.get("item_type")
        withheld_keys = envelope.get("withheld_payload_keys")
        withheld_digests = envelope.get("withheld_payload_digests")
        persisted_payload_fingerprint = envelope.get("persisted_payload_fingerprint")
        from exegesis_engine.retrieval.service import stable_fingerprint

        if (
            envelope.get("payload_persisted") is not True
            or not isinstance(persisted_payload, dict)
            or not isinstance(persisted_item_type, str)
            or not persisted_item_type.strip()
            or not isinstance(withheld_keys, list)
            or any(key not in _DURABLE_BASKET_ITEM_WITHHELD_KEY_NAMES for key in withheld_keys)
            or not isinstance(withheld_digests, dict)
            or sorted(withheld_digests) != sorted(withheld_keys)
            or any(
                not isinstance(digest, str) or not digest.strip()
                for digest in withheld_digests.values()
            )
            or not isinstance(persisted_payload_fingerprint, str)
        ):
            return None
        try:
            verified_payload_fingerprint = stable_fingerprint(persisted_payload)
        except (TypeError, ValueError):
            return None
        if verified_payload_fingerprint != persisted_payload_fingerprint or any(
            key not in metadata or metadata[key] != value
            for key, value in self._durable_basket_metadata_root(persisted_payload).items()
        ):
            return None

        payload = dict(persisted_payload)
        if self._is_retrieval_promotion_item_id(item_id):
            if not self._durable_retrieval_promotion_is_valid(
                item_id, metadata, payload, withheld_keys, opening=opening,
            ):
                if after_read is None:
                    self._record_invalid_durable_promotion(item_id)
                else:
                    after_read.callback(self._record_invalid_durable_promotion, item_id)
                return None
            payload_item_type = payload.get("item_type")
            # ``item_type`` participates in retrieval's basket-item fingerprint.
            # Treat the envelope as a mirror of that authenticated value, never
            # as independent input that can redirect downstream context
            # gathering after restart.
            if not isinstance(payload_item_type, str) or persisted_item_type != payload_item_type:
                return None
            persisted_item_type = payload_item_type
        self._apply_durable_lifecycle_status(item_id, payload, lifecycle_status)
        doc_id = self._basket_item_source_document_id(payload)
        derived_label = item_id
        store = self._basket_store(opening)
        if doc_id and store is not None:
            doc_label = store.db.get_document_label(doc_id)
            if doc_label:
                derived_label = doc_label
        return BasketItem(
            id=item_id,
            item_type=persisted_item_type,
            # The presentation label is derived live from the trust store via doc_id.
            # The durable record deliberately holds no title to rebuild it from.
            label=derived_label,
            payload=payload,
        )

    def _record_invalid_durable_promotion(self, item_id: str) -> None:
        self._record_audit_event(
            "retrieval.durable_basket_item_invalid",
            {"item_id": item_id, "reason": "invalid_retrieval_promotion"},
        )

    @classmethod
    def _is_retrieval_promotion_item(
        cls, item_id: str, payload: dict[str, object]
    ) -> bool:
        """Report whether an item names and claims a retrieval promotion."""

        return (
            cls._is_retrieval_promotion_item_id(item_id)
            and cls._payload_claims_retrieval_promotion(payload)
        )

    @staticmethod
    def _is_retrieval_promotion_item_id(item_id: str) -> bool:
        """Report whether an item id names a retrieval promotion.

        Retrieval mints promotion ids case-insensitively, so match the way the
        retrieval payload contract does rather than on exact case.
        """

        return item_id.casefold().startswith("retrieval:")

    def _apply_durable_lifecycle_status(
        self,
        item_id: str,
        payload: dict[str, object],
        lifecycle_status: str,
    ) -> None:
        """Make the lifecycle row's status the payload's status.

        One rule for both readers of durable truth: restart reconstruction and
        the in-session refresh, so neither can drift from the other.
        """

        if self._is_retrieval_promotion_item_id(item_id):
            self._overlay_durable_retrieval_lifecycle(payload, lifecycle_status)
        elif "lifecycle_status" in payload:
            payload["lifecycle_status"] = lifecycle_status

    def _document_deletion_state(
        self, doc_id: str, *, opening: ProjectStore | None = None, capture_time: str | None = None,
    ) -> str | None:
        """Durable deletion state for one source document.

        Raises whatever the trust store raises: an unreadable probe is a
        storage fault, and every caller here has to fail closed on it rather
        than treat "could not read" as "not deleted".

        The read goes through the store's public accessor.  Reaching into its
        connection manager and hand-writing the query would bind this surface to
        a private contract that the store is free to change.
        """

        db = self._basket_store(opening).db
        if capture_time is not None:
            return db.get_document_deletion_state(doc_id, capture_time=capture_time)
        return db.get_document_deletion_state(doc_id)

    def _manual_basket_source_state(
        self, item: BasketItem, source_id: str, *, opening: ProjectStore | None = None,
    ) -> str | None:
        bound_at = item.payload.get("source_reference_at") or item.payload.get("captured_at")
        if isinstance(bound_at, str):
            return self._document_deletion_state(source_id, opening=opening, capture_time=bound_at)
        return self._document_deletion_state(source_id, opening=opening)

    def resolve_basket_capture_document_id(self, reference: str, capture_time: str) -> str | None:
        """Find the immutable source for a retained Basket capture."""
        with self._mutation_lock:
            store = self._project_store
            if store is None:
                return None
            return store.db.resolve_basket_capture_document_id(reference, capture_time)

    @staticmethod
    def _optional_promotion_ref(
        payload: dict[str, object], key: str
    ) -> str | None:
        value = payload.get(key)
        return value.strip() if isinstance(value, str) and value.strip() else None

    @staticmethod
    def _version_content_matches_hash(
        version: dict[str, Any], source_hash: str | None
    ) -> bool:
        """Whether a version row's content hashes to ``source_hash`` (None matches any)."""

        if source_hash is None:
            return True
        content = version.get("content")
        return (
            isinstance(content, str)
            and hashlib.sha256(content.encode("utf-8")).hexdigest() == source_hash
        )

    def _promotion_source_version_binding(
        self, payload: dict[str, object]
    ) -> tuple[str, str, str] | None:
        """Return the source reference, store document ID and pinned version ID."""
        doc_id = self._basket_item_source_document_id(payload)
        pinned = self._optional_promotion_ref(payload, "doc_version")
        if doc_id is None or pinned is None:
            return None
        if payload.get(_DURABLE_PROMOTION_CAPTURED_VERSION_KEY, pinned) != pinned:
            return None
        captured_document_id = self._optional_promotion_ref(
            payload, _DURABLE_PROMOTION_CAPTURED_DOCUMENT_KEY
        )
        return doc_id, captured_document_id or doc_id, pinned

    def _captured_promotion_source_version(
        self, payload: dict[str, object], *, opening: ProjectStore | None = None,
    ) -> dict[str, object] | None:
        """Read the immutable version identified by the promotion, if valid."""
        store = self._basket_store(opening)
        if store is None:
            return None
        binding = self._promotion_source_version_binding(payload)
        if binding is None:
            return None
        doc_id, history_document_id, pinned = binding
        with store.document_read_transaction():
            version = store.get_document_version(pinned)
            source_hash = self._optional_promotion_ref(payload, "source_hash")
            if (
                version is None
                or version.get("document_id") != history_document_id
                or not self._version_content_matches_hash(version, source_hash)
            ):
                return None
            head = store.get_exact_document_history(
                history_document_id, limit=1, include_content=False
            )
        return {
            **version,
            "document_id": doc_id,
            "match_count": 1,
            "is_latest": bool(head) and head[0].get("version_id") == pinned,
        }

    def _bind_promotion_to_canonical_source(
        self, item_id: str, payload: dict[str, object], *, opening: ProjectStore | None = None,
    ) -> None:
        """Bind a new promotion to the version it names in canonical history."""

        from exegesis_engine.retrieval.constants import FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE

        # Only this method assigns the durable anchors on admission.
        payload.pop(_DURABLE_PROMOTION_CAPTURED_VERSION_KEY, None)
        payload.pop(_DURABLE_PROMOTION_CAPTURED_DOCUMENT_KEY, None)
        doc_id = self._basket_item_source_document_id(payload)
        pinned = self._optional_promotion_ref(payload, "doc_version")
        store = self._basket_store(opening)
        if store is None or doc_id is None or pinned is None:
            raise ValueError("Retrieved content requires a canonical source version")
        version = store.get_document_version(pinned)
        if version is None:
            raise ValueError("Retrieved content has no matching canonical source version")
        source_hash = self._optional_promotion_ref(payload, "source_hash")
        source_row_id = self._promotion_source_row_id(doc_id, opening=opening)
        if version.get("document_id") != source_row_id:
            reason = "version_belongs_to_other_document"
            message = "captured source version belongs to another document"
        elif not self._version_content_matches_hash(version, source_hash):
            reason = "source_hash_mismatch"
            message = "captured source version has a source hash mismatch"
        else:
            if payload.get("basket_promotion_source") == FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE:
                rejection = self._excerpt_lookup_promotion_identity_rejection(payload)
            else:
                rejection = self._retrieval_run_promotion_identity_rejection(payload)
            if rejection is not None:
                raise ValueError(f"retrieval promotion payload failed basket admission: {rejection}")
            payload[_DURABLE_PROMOTION_CAPTURED_VERSION_KEY] = pinned
            payload[_DURABLE_PROMOTION_CAPTURED_DOCUMENT_KEY] = source_row_id
            return
        self._record_audit_event(
            "retrieval.promotion_captured_version_rejected",
            {"item_id": item_id, "document_id": doc_id, "reason": reason},
        )
        raise ValueError(message)

    def _retrieval_run_promotion_identity_rejection(self, payload: dict[str, object]) -> str | None:
        """Compare a search offer with the current project's compact retrieval event."""

        from exegesis_engine.audit.redaction import sanitize_audit_payload

        fingerprint = payload.get("retrieval_evidence_fingerprint")
        if not isinstance(fingerprint, str) or self._audit_log is None:
            return "stale_retrieval_evidence_fingerprint"
        try:
            event = self._audit_log._read_retrieval_run_evidence(fingerprint)
        except (OSError, ValueError, sqlite3.Error):
            return "stale_retrieval_evidence_fingerprint"
        if event is None or event.get("retrieval_evidence_fingerprint") != fingerprint:
            return "stale_retrieval_evidence_fingerprint"
        for field in ("query_fingerprint", "fts_match_query_fingerprint", "result_fingerprint"):
            if payload.get(field) != event.get(field):
                return f"stale_{field}"

        evidence = event.get("retrieval_evidence")
        manifest = event.get("retrieval_manifest")
        if not isinstance(evidence, dict) or not isinstance(manifest, dict):
            return "stale_retrieval_evidence_fingerprint"
        constraints_fingerprint = evidence.get("query_constraints_fingerprint")
        if not isinstance(constraints_fingerprint, str) or (
            payload.get("query_constraints_fingerprint") != constraints_fingerprint
        ):
            return "stale_query_constraints_fingerprint"
        for field, expected in (
            ("query_scope", event.get("query_scope")),
            ("query_intent", evidence.get("query_intent")),
            ("query_date_range", evidence.get("query_date_range")),
        ):
            claim = payload.get(field)
            if claim is not None and sanitize_audit_payload({field: claim}).get(field) != expected:
                return f"stale_{field}"

        item_fingerprints = manifest.get("basket_item_fingerprints")
        if not isinstance(item_fingerprints, list) or payload.get("basket_item_fingerprint") not in item_fingerprints:
            return "stale_basket_item_fingerprint"
        return None

    @staticmethod
    def _excerpt_lookup_promotion_identity_rejection(payload: dict[str, object]) -> str | None:
        """Check deterministic lookup identity before admission and after reopen."""

        if payload.get("retrieval_evidence_fingerprint") is not None:
            return "stale_retrieval_evidence_fingerprint"

        from exegesis_engine.retrieval.constants import (
            FTS_FIRST_RETRIEVAL_MODE,
            FTS_RETRIEVAL_BACKEND,
            FTS_SOURCE_STRATEGY,
        )
        from exegesis_engine.retrieval.fingerprints import (
            build_excerpt_lookup_fingerprint,
            build_excerpt_lookup_promotion_fingerprints,
            canonicalize_span,
        )

        span = canonicalize_span(payload.get("span"))
        if (
            span is None
            or payload.get("lookup_resolution") != "fts"
            or payload.get("source_strategy") != FTS_SOURCE_STRATEGY
            or payload.get("retrieval_source_strategy") != FTS_SOURCE_STRATEGY
            or payload.get("retrieval_backend") != FTS_RETRIEVAL_BACKEND
            or payload.get("retrieval_mode") != FTS_FIRST_RETRIEVAL_MODE
            or "query_constraints" in payload
            or "query_constraints_fingerprint" in payload
        ):
            return "stale_excerpt_lookup_fingerprint"
        lookup_fingerprint = build_excerpt_lookup_fingerprint(
            excerpt_id=payload["excerpt_id"],
            doc_id=payload["doc_id"],
            source_hash=payload["source_hash"],
            span=span,
            text_hash=payload["excerpt_text_hash"],
            source_strategy=FTS_SOURCE_STRATEGY,
            retrieval_backend=FTS_RETRIEVAL_BACKEND,
            retrieval_mode=FTS_FIRST_RETRIEVAL_MODE,
            lookup_resolution="fts",
        )
        if payload["excerpt_lookup_fingerprint"] != lookup_fingerprint:
            return "stale_excerpt_lookup_fingerprint"
        lookup_query, lookup_result = build_excerpt_lookup_promotion_fingerprints(
            excerpt_id=payload["excerpt_id"],
            doc_id=payload["doc_id"],
            source_hash=payload["source_hash"],
            excerpt_fingerprint=payload["excerpt_fingerprint"],
            excerpt_lookup_fingerprint=lookup_fingerprint,
            source_strategy=FTS_SOURCE_STRATEGY,
            retrieval_backend=FTS_RETRIEVAL_BACKEND,
            retrieval_mode=FTS_FIRST_RETRIEVAL_MODE,
            lookup_resolution="fts",
        )
        if payload["query_fingerprint"] != lookup_query:
            return "stale_query_fingerprint"
        if payload["fts_match_query_fingerprint"] != lookup_query:
            return "stale_fts_match_query_fingerprint"
        if payload["result_fingerprint"] != lookup_result:
            return "stale_result_fingerprint"
        return None

    def _promotion_source_row_id(self, doc_id: str, *, opening: ProjectStore | None = None) -> str:
        """The store row a retrieval label names now: its active document, else the id as given."""
        try:
            return self._basket_store(opening).resolve_active_document_id(doc_id) or doc_id
        except (TypeError, ValueError):
            return doc_id

    def _captured_source_link_status(self, item: BasketItem, *, opening: ProjectStore | None = None) -> str:
        """Link status for a promotion with no lifecycle row of its own yet.

        A promotion admitted against a version the document has since moved past
        is already ``changed`` at the moment it is persisted; recording it as
        ``current`` would assert a currency the capture never had.
        """

        captured = self._captured_promotion_source_version(item.payload, opening=opening)
        return (
            "changed"
            if isinstance(captured, dict) and captured.get("is_latest") is False
            else "current"
        )

    @staticmethod
    def _payload_claims_retrieval_promotion(payload: dict[str, object]) -> bool:
        """Report whether a payload claims retrieval promotion provenance.

        A promotion payload names its own identity and carries the fingerprints
        retrieval issues with it.  A basket item that merely uses a
        retrieval-style id and carries none of that — a label-only entry, say —
        makes no promotion claim, so there is no promotion contract to hold it
        to; it is checked as the ordinary basket item it is.  Any payload that
        does claim provenance goes through promotion validation, including one
        whose claimed identity disagrees with the id it was filed under.
        """

        if not isinstance(payload, dict):
            return False
        return any(key in payload for key in _RETRIEVAL_PROMOTION_CLAIM_KEYS)

    @staticmethod
    def _basket_item_source_document_id(payload: dict[str, object]) -> str | None:
        source = (
            payload.get("doc_id") or payload.get("source_document_id")
            or payload.get("document_id")
        )
        return source if isinstance(source, str) and source.strip() else None

    def _basket_source_record_ids(
        self, selection: tuple[BasketItem, ...] | BasketSourceTarget,
    ) -> set[int]:
        if isinstance(selection, tuple):
            return {id(item) for item in selection}

        matched = set()
        for item in self.state.basket.items:
            payload = item.payload
            candidate_id = str(payload.get("document_id") or payload.get("source_document_id") or "")
            # A display alias can be reused by another document when a project opens.
            if selection.document_id and candidate_id:
                if selection.document_id == candidate_id:
                    matched.add(id(item))
                continue
            if not selection.display_slug:
                continue
            candidate_slug = payload.get("source_document_slug")
            if candidate_id:
                candidate_slug = self._basket_source_display_slug(candidate_id, selection.document_ids_by_slug)
            if candidate_slug == selection.display_slug:
                matched.add(id(item))
        return matched

    def _basket_source_display_slug(
        self, document_id: str, document_ids_by_slug: tuple[tuple[str, str], ...],
    ) -> str | None:
        direct = next((slug for slug, candidate in document_ids_by_slug if candidate == document_id), None)
        if direct is not None:
            return direct
        label = self.active_document_label(document_id)
        if label is None:
            return None
        return next((slug for slug, candidate in document_ids_by_slug if candidate == label), None)

    def project_basket_source_status(
        self,
        matched_items: tuple[BasketItem, ...] | BasketSourceTarget,
        *,
        status: str,
    ) -> bool:
        """Update the display status of current records selected by the client."""
        with self._mutation_lock:
            matched = self._basket_source_record_ids(matched_items)
            if not matched:
                return False
            updated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            items = []
            changed = False
            for item in self.state.basket.items:
                current = str(item.payload.get("source_status") or "current")
                if id(item) in matched and current not in ("source_deleted", status):
                    item = dataclasses.replace(item, payload={
                        **item.payload,
                        "source_status": status,
                        "source_status_updated_at": updated_at,
                    })
                    changed = True
                items.append(item)
            if changed:
                self.state.basket.items = items
            return changed

    def project_basket_trash_display(
        self,
        matched_items: tuple[BasketItem, ...] | BasketSourceTarget,
        *,
        source_slug: str,
        source_title: str,
    ) -> bool:
        """Refresh manual basket display fields from an already registered trash entry."""
        with self._mutation_lock:
            matched = self._basket_source_record_ids(matched_items)
            if not matched:
                return False
            updated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            items = []
            changed = False
            for item in self.state.basket.items:
                if (
                    id(item) in matched
                    and item.payload.get("source_status") != "source_deleted"
                    and not self._is_retrieval_promotion_item(item.id, item.payload)
                ):
                    item = dataclasses.replace(item, payload={
                        **item.payload,
                        "source_document_slug": source_slug,
                        "source_title": source_title,
                        "source_status": "trashed",
                        "source_status_updated_at": updated_at,
                    })
                    changed = True
                items.append(item)
            if changed:
                self.state.basket.items = items
            return changed

    def project_basket_restore_display(
        self,
        matched_items: tuple[BasketItem, ...] | BasketSourceTarget,
        *,
        source_document_id: str,
        source_slug: str,
        source_title: str,
    ) -> bool:
        """Rebind current basket records after a successful registered Restore."""
        with self._mutation_lock:
            matched = self._basket_source_record_ids(matched_items)
            if not matched:
                return False
            now = datetime.now(timezone.utc)
            updated_at = now.replace(microsecond=0).isoformat()
            items = []
            changed = False
            for item in self.state.basket.items:
                if id(item) in matched and str(item.payload.get("source_status") or "current") != "source_deleted":
                    source_key = "document_id" if item.item_type == "document" else "source_document_id"
                    payload = {
                        **item.payload,
                        source_key: source_document_id,
                        "source_document_slug": source_slug,
                        "source_title": source_title,
                        "source_status": "restored",
                        "source_status_updated_at": updated_at,
                    }
                    if (
                        item.payload.get(source_key) != source_document_id
                        and item.payload.get("captured_at")
                        and not self._is_retrieval_promotion_item(item.id, item.payload)
                    ):
                        payload["source_reference_at"] = now.isoformat()
                    item = dataclasses.replace(item, payload=payload)
                    changed = True
                items.append(item)
            if changed:
                self.state.basket.items = items
            return changed

    def _refresh_durable_basket_lifecycle(self, *, opening: ProjectStore | None = None) -> set[str]:
        """Re-read lifecycle truth for the basket items held in memory.

        Trashing, restoring or permanently deleting a source transitions its
        basket lifecycle rows in the trust store, not the promotion payloads an
        open session is holding.  Without this refresh only a restart would
        notice, and a session that promoted an excerpt before deleting its
        source would keep feeding that source to a model.

        Returns the item ids whose durable state could not be read.  A locked or
        damaged store must not read as "still current": the ids come back so the
        caller can withhold those items, which is the fail-closed behaviour this
        refresh exists to provide.
        """

        unreadable: set[str] = set()
        store = self._basket_store(opening)
        if store is None:
            return unreadable
        items = self.state.basket.items
        replacements: dict[int, BasketItem] = {}
        for index, item in enumerate(items):
            try:
                lifecycle = store.db.get_basket_lifecycle(
                    item.id,
                    retrieval_promotion=self._is_retrieval_promotion_item(
                        item.id, item.payload
                    ),
                )
            except Exception:
                unreadable.add(item.id)
                self._record_basket_source_state_unavailable(item.id, "lifecycle_read_failed")
                continue
            if lifecycle is not None and "status_anomaly" not in lifecycle:
                lifecycle_status = lifecycle.get("status")
                if isinstance(lifecycle_status, str) and lifecycle_status.strip():
                    payload = dict(item.payload)
                    self._apply_durable_lifecycle_status(item.id, payload, lifecycle_status)
                    if payload.get("lifecycle_status") != item.payload.get("lifecycle_status"):
                        replacements[index] = dataclasses.replace(item, payload=payload)
                    continue
            doc_id = self._basket_item_source_document_id(item.payload)
            if doc_id is not None:
                promotion = self._is_retrieval_promotion_item(item.id, item.payload)
                try:
                    deletion_state = (
                        self._document_deletion_state(doc_id, opening=opening) if promotion
                        else self._manual_basket_source_state(item, doc_id, opening=opening)
                    )
                except Exception:
                    unreadable.add(item.id)
                    self._record_basket_source_state_unavailable(item.id, "deletion_state_read_failed")
                    continue
                if (
                    deletion_state is not None
                    and deletion_state != item.payload.get("lifecycle_status")
                    and not promotion
                ):
                    # A deletion state is a document word (``active``), not a
                    # basket lifecycle status, so it is never written onto a
                    # promotion; the read above still withholds a promotion
                    # whose source state is unreadable.
                    replacements[index] = dataclasses.replace(
                        item, payload={**item.payload, "lifecycle_status": deletion_state}
                    )
        if replacements:
            self.state.basket.items = [replacements.get(index, item) for index, item in enumerate(items)]
        return unreadable

    def _record_basket_source_state_unavailable(
        self, item_id: str | None, reason: str
    ) -> None:
        """Name the storage fault that withheld basket state from context.

        ``item_id`` is ``None`` when the unreadable value is the promotion
        membership list itself, which names no single item: the fault withheld
        every promotion rather than one of them.
        """

        self._record_audit_event(
            "basket.source_state_unavailable",
            {"basket_item_id": item_id, "reason": reason},
        )

    def _basket_items_available_for_context(self, *, opening: ProjectStore | None = None) -> list[BasketItem]:
        """Use authoritative lifecycle/source truth and fail closed on anomalies.

        A removed original is not retrievable, but an explicit manual basket
        capture may still contribute its saved text. Resolve that exception
        from the encrypted snapshot, never a mutable in-session payload.

        Ordinary lookup eligibility uses the store's published allowlists.
        The only removal exception is an authenticated existing basket capture;
        unknown states and unreadable membership/source truth still fail closed.
        """

        store = self._basket_store(opening)
        if store is None:
            # No project store means no durable lifecycle truth to consult, not
            # an empty basket: the in-memory basket is the context.
            return list(self.state.basket.items)
        # ``_refresh_durable_basket_lifecycle`` stamps a non-promotion payload's
        # ``lifecycle_status`` from whichever source answered: the item's own
        # basket lifecycle row, or — when it has none — its source document's
        # deletion state.  The two vocabularies are disjoint apart from
        # ``trashed``, so the payload value is checked against the union of what
        # each one considers eligible.
        eligible_payload_statuses = (
            CONTEXT_ELIGIBLE_BASKET_LIFECYCLE_STATUSES
            | CONTEXT_ELIGIBLE_DOCUMENT_DELETION_STATES
        )
        unreadable = self._refresh_durable_basket_lifecycle(opening=opening)
        try:
            lifecycles = store.db.get_context_eligible_basket_lifecycles()
        except Exception:
            # An unreadable eligibility projection is a storage fault, not an empty basket.
            self._record_audit_event(
                "basket.context_eligibility_unavailable",
                {"basket_item_count": len(self.state.basket.items)},
            )
            return []
        eligible = {
            lifecycle["basket_item_id"]: lifecycle
            for lifecycle in lifecycles
            if isinstance(lifecycle.get("basket_item_id"), str)
            and lifecycle.get("retrieval_promotion") is True
            and "metadata_anomaly" not in lifecycle
            and "status_anomaly" not in lifecycle
        }
        available: list[BasketItem] = []
        items = self.state.basket.items
        replacements: dict[int, BasketItem] = {}
        for index, item in enumerate(items):
            if item.id in unreadable:
                continue
            if not self._is_retrieval_promotion_item(item.id, item.payload):
                lifecycle_status = item.payload.get("lifecycle_status")
                if (
                    lifecycle_status in _REMOVED_SOURCE_LIFECYCLE_STATUSES
                    or lifecycle_status in _REMOVED_SOURCE_DELETION_STATES
                ):
                    capture = self._retained_manual_basket_capture(item, opening=opening)
                    if capture is not None:
                        available.append(capture)
                    continue
                # ``None`` means nothing has stamped a status onto this payload,
                # which is not a claim that the source is gone.  Any other value
                # has to be one the store publishes as eligible; an unrecognised
                # status is an anomaly and is withheld.
                if (
                    lifecycle_status is not None
                    and lifecycle_status not in eligible_payload_statuses
                ):
                    continue
                doc_id = self._basket_item_source_document_id(item.payload)
                if doc_id is not None:
                    try:
                        deletion_state = self._manual_basket_source_state(item, doc_id, opening=opening)
                    except Exception:
                        # A source whose state is unknown may be trashed.
                        self._record_basket_source_state_unavailable(
                            item.id, "deletion_state_read_failed"
                        )
                        continue
                    # A document with no durable row answers ``None``: it is
                    # unknown to the store, not deleted by it.  A state the
                    # store does hold must be one it calls eligible.
                    if (
                        deletion_state is not None
                        and deletion_state not in CONTEXT_ELIGIBLE_DOCUMENT_DELETION_STATES
                    ):
                        if deletion_state != lifecycle_status:
                            replacements[index] = dataclasses.replace(
                                item, payload={**item.payload, "lifecycle_status": deletion_state}
                            )
                        continue
                available.append(item)
                continue
            # A payload that claims promotion provenance is held to the whole
            # promotion contract, identity first: one that names a different
            # promotion is withheld, not treated as an ordinary item.
            if (
                item.payload.get("item_id") != item.id
                or item.payload.get("basket_item_id") != item.id
            ):
                self._record_audit_event(
                    "basket.promotion_identity_mismatch",
                    {"basket_item_id": item.id},
                )
                continue
            # Only the store's projection makes a promotion eligible. A
            # promotion whose source the store holds no row for is withheld:
            # the encrypted store is the only source of project content.
            lifecycle = eligible.get(item.id)
            if lifecycle is None:
                capture = self._retained_promotion_basket_capture(item, opening=opening)
                if capture is not None:
                    available.append(capture)
                continue
            metadata = lifecycle.get("metadata")
            status = lifecycle.get("status")
            if not isinstance(metadata, dict) or not isinstance(status, str):
                continue
            durable_item = self._basket_item_from_durable_metadata(
                item.id, metadata, status, opening=opening,
            )
            if durable_item is None:
                continue
            binding = self._promotion_source_version_binding(durable_item.payload)
            if binding is None:
                continue
            _, source_id, version_id = binding
            try:
                if not store.db.document_version_exists(
                    version_id, document_id=source_id
                ):
                    continue
            except Exception:
                self._record_basket_source_state_unavailable(
                    item.id, "promotion_capture_read_failed"
                )
                continue
            # Context uses the validated durable item, never the in-session one,
            # whose payload dictionary a caller can still change; withheld
            # excerpt text then resolves through the trust store.
            available.append(durable_item)
        if replacements:
            self.state.basket.items = [replacements.get(index, item) for index, item in enumerate(items)]
        return available

    def _retained_promotion_basket_capture(
        self, item: BasketItem, *, opening: ProjectStore | None = None,
    ) -> BasketItem | None:
        """Authenticate a removed-source promotion against its captured version."""
        with self._mutation_lock:
            try:
                store = self._basket_store(opening)
                # Publish any invalid-evidence observation after the read exits.
                # Hold the project lock until then so the observed state cannot change.
                with (
                    store.db.action_audit_publication(),
                    ExitStack() as after_read,
                    store.document_read_transaction(),
                ):
                    lifecycle = store.db.get_basket_lifecycle(item.id, retrieval_promotion=True)
                    if (
                        not isinstance(lifecycle, dict)
                        or "metadata_anomaly" in lifecycle or "status_anomaly" in lifecycle
                        or lifecycle.get("status") not in _REMOVED_SOURCE_LIFECYCLE_STATUSES
                        or not isinstance(lifecycle.get("metadata"), dict)
                    ):
                        return None
                    capture = self._basket_item_from_durable_metadata(
                        item.id, lifecycle["metadata"], lifecycle["status"], after_read=after_read, opening=opening,
                    )
                    if capture is None:
                        return None
                    source_id = self._basket_item_source_document_id(capture.payload)
                    if (
                        not source_id
                        or self._document_deletion_state(source_id, opening=opening) not in _REMOVED_SOURCE_DELETION_STATES
                    ):
                        return None
                    if self._captured_promotion_source_version(capture.payload, opening=opening) is not None:
                        return capture
            except Exception:
                self._record_basket_source_state_unavailable(item.id, "promotion_capture_read_failed")
        return None

    @staticmethod
    def _manual_basket_capture_text(item: BasketItem) -> str | None:
        key = {"document": "content", "excerpt": "selected_text"}.get(item.item_type.strip().casefold())
        text = item.payload.get(key) if key else None
        return text if isinstance(text, str) and text.strip() else None

    def _retained_manual_basket_capture(
        self, item: BasketItem, *, opening: ProjectStore | None = None,
    ) -> BasketItem | None:
        """Use only saved membership/text while the source is canonically removed."""
        source_id = self._basket_item_source_document_id(item.payload)
        if self._basket_store(opening) is None or not source_id:
            return None
        try:
            if item.id in self._durably_recorded_promotion_ids(opening=opening):
                return None
            state = self._manual_basket_source_state(item, source_id, opening=opening)
            if state not in _REMOVED_SOURCE_DELETION_STATES:
                return None
            for saved in self._read_manual_basket_items(opening=opening):
                if (
                    saved.id == item.id
                    and saved.item_type == item.item_type
                    and self._basket_item_source_document_id(saved.payload) == source_id
                    and self._manual_basket_capture_text(saved) is not None
                ):
                    return dataclasses.replace(saved, payload={**saved.payload, "lifecycle_status": state})
        except Exception:
            self._record_basket_source_state_unavailable(item.id, "manual_capture_read_failed")
        return None

    def _durable_retrieval_promotion_is_valid(
        self,
        item_id: str,
        metadata: dict[str, object],
        payload: dict[str, object],
        withheld_keys: list[object],
        *,
        opening: ProjectStore | None = None,
    ) -> bool:
        """Validate the content-free fingerprints retained for a promotion.

        The fingerprints are retrieval's own contract, so they are recomputed
        with retrieval's helpers rather than reimplemented here.  The mutable
        lifecycle row must also match the append-only event the trust store
        wrote for its current state; that independent row anchors provenance
        fields whose original retrieval fingerprint cannot be recomputed after
        content withholding.  Validation does not depend on whether a retrieval
        service happens to be attached to this session.

        Withholding document content costs some of that recomputation: a
        fingerprint retrieval minted over a title or the matched terms cannot be
        reproduced from a record that deliberately does not hold them.  Every
        canonical promotion withholds inputs of ``basket_item_fingerprint``, and
        ``promotion_item_fingerprint`` covers the promotion as retrieval
        published it, so neither is recomputed.  The envelope's
        ``persisted_payload_fingerprint``, which the caller checks over the
        whole reduced payload, is the integrity check for the durable form; the
        per-key digests in ``withheld_payload_digests`` still bind the withheld
        values.
        """

        from exegesis_engine.retrieval.constants import FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE
        from exegesis_engine.retrieval.service import build_excerpt_fingerprint, canonicalize_span, stable_fingerprint

        if payload.get("item_id") != item_id or payload.get("basket_item_id") != item_id:
            return False
        store = self._basket_store(opening)
        if store is None:
            return False
        try:
            anchored_metadata = (
                store.db.get_basket_lifecycle_metadata_anchor(
                    item_id, retrieval_promotion=True
                )
            )
        except Exception:
            return False
        if not isinstance(anchored_metadata, dict):
            # A missing, malformed, or ambiguous event proves nothing, so the
            # promotion fails closed here rather than falling back to the very
            # mutable row the anchor exists to check.
            return False
        anchored_envelope = anchored_metadata.get(_DURABLE_BASKET_ITEM_ENVELOPE_KEY)
        current_envelope = metadata.get(_DURABLE_BASKET_ITEM_ENVELOPE_KEY)
        if not isinstance(anchored_envelope, dict) or not isinstance(current_envelope, dict):
            return False

        if any(
            anchored_envelope.get(key) != current_envelope.get(key)
            for key in _DURABLE_PROMOTION_ANCHORED_ENVELOPE_KEYS
        ):
            return False

        withheld = {key for key in withheld_keys if isinstance(key, str)}
        envelope_item_type = current_envelope.get("item_type")

        payload_item_type = payload.get("item_type")
        expected_item_type = (
            payload_item_type
            if isinstance(payload_item_type, str) and payload_item_type.strip()
            else "excerpt"
        )
        if envelope_item_type != expected_item_type:
            return False

        for required_field in _DURABLE_PROMOTION_REQUIRED_FIELDS:
            value = payload.get(required_field)
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                return False
        doc_id = payload.get("doc_id")
        if not isinstance(doc_id, str):
            return False
        source_document_id = payload.get(_DURABLE_PROMOTION_CAPTURED_DOCUMENT_KEY, doc_id)
        if not isinstance(source_document_id, str) or metadata.get("source_document_id") != source_document_id:
            return False
        source_record = payload.get("doc_source_record")
        if not isinstance(source_record, dict):
            return False
        source_fingerprint = payload.get("doc_source_record_fingerprint")
        if source_record.get("doc_source_record_fingerprint") != source_fingerprint:
            return False
        if not any(
            key.startswith(f"{_DURABLE_BASKET_ITEM_SOURCE_RECORD_KEY}.") for key in withheld
        ):
            expected_source_fingerprint = stable_fingerprint(
                {
                    key: value
                    for key, value in source_record.items()
                    if key != "doc_source_record_fingerprint"
                }
            )
            if source_fingerprint != expected_source_fingerprint:
                return False
        for source_key in _DURABLE_PROMOTION_SOURCE_MIRRORED_KEYS:
            payload_value = payload.get(source_key)
            source_value = source_record.get(source_key)
            if type(payload_value) is not type(source_value) or payload_value != source_value:
                return False
        span = canonicalize_span(payload.get("span"))
        if span is None or payload.get("excerpt_fingerprint") != build_excerpt_fingerprint(
            doc_id=doc_id,
            excerpt_id=payload["excerpt_id"],
            span=span,
            text_hash=payload["excerpt_text_hash"],
            source_hash=payload["source_hash"],
        ):
            return False
        if payload.get("basket_promotion_source") == FTS_EXCERPT_LOOKUP_BASKET_PROMOTION_SOURCE:
            if self._excerpt_lookup_promotion_identity_rejection(payload) is not None:
                return False
        else:
            query_constraints = payload.get("query_constraints")
            if not isinstance(query_constraints, dict) or payload.get(
                "query_constraints_fingerprint"
            ) != stable_fingerprint(query_constraints):
                return False
        # ``basket_item_fingerprint`` and ``promotion_item_fingerprint`` cover
        # withheld inputs, so neither can be recomputed (see the docstring);
        # the basket fingerprint is checked for membership in its history.
        basket_fingerprint = payload.get("basket_item_fingerprint")
        basket_fingerprints = payload.get("basket_item_fingerprints")
        return isinstance(basket_fingerprints, list) and basket_fingerprint in basket_fingerprints

    def _overlay_durable_retrieval_lifecycle(
        self,
        payload: dict[str, object],
        lifecycle_status: str,
    ) -> None:
        """Overlay authoritative lifecycle truth as metadata no fingerprint covers.

        The lifecycle row, not the promotion payload, is what a document
        transition updates, so an open session and a restart both have to be
        told the row's status.  Where that status is written decides whether
        the record's fingerprints still mean anything.

        Every fingerprint here is retrieval's, carried verbatim and never
        re-minted (a live payload still holds the ``title_hint`` the durable
        record withholds, so re-minting would not be deterministic).  The
        overlay therefore never writes into ``doc_source_record``, retrieval's
        snapshot of the source at promotion time, which
        ``doc_source_record_fingerprint`` covers.  The live status goes to the
        payload's own ``lifecycle_status``, which no fingerprint covers and
        which is re-read from the lifecycle row on every load.  Retrieval reads
        the two the same way round: the item's ``lifecycle_status`` wins and
        the record's copy is only a fallback.
        """

        source_record = payload.get("doc_source_record")
        basket_fingerprints = payload.get("basket_item_fingerprints")
        # Only overlay onto a payload carrying the promotion shape this
        # contract describes; anything else is not a record whose status this
        # method is entitled to speak for.
        if (
            payload.get("lifecycle_status") == lifecycle_status
            or not isinstance(source_record, dict)
            or not isinstance(basket_fingerprints, list)
        ):
            return
        payload["lifecycle_status"] = lifecycle_status

    def _durable_basket_item_link_status(self, item: BasketItem, *, opening: ProjectStore | None = None) -> str:
        """Lifecycle status to persist alongside an item's promotion link.

        An existing row already reflects durable document truth — the trust
        store transitions basket rows itself when a source document is trashed,
        restored or permanently deleted — so reuse it rather than asserting a
        status the source state would reject.
        """

        lifecycle = self._basket_store(opening).db.get_basket_lifecycle(
            item.id, retrieval_promotion=True
        )
        if lifecycle is None:
            return self._captured_source_link_status(item, opening=opening)
        status = lifecycle.get("status")
        return status if isinstance(status, str) and status.strip() else "current"

    def _durably_recorded_promotion_ids(self, *, opening: ProjectStore | None = None) -> set[str]:
        """The promotion ids durable membership currently names.

        This is the record durable retirement is anchored to.  A live basket
        item's payload dictionary is caller-mutable, so its claim keys cannot
        decide whether removing the item retires a durable record; the store's
        membership list cannot be edited that way, and it is keyed by the item
        id, which is frozen on the item.

        An unreadable membership row raises rather than answering an empty set:
        every caller here is deciding what to retire, and reading "no durable
        promotions" from a fault would retire nothing and report success.
        """

        store = self._basket_store(opening)
        if store is None:
            return set()
        membership = store.db.get_project_metadata(
            _DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY
        )
        if not isinstance(membership, (list, tuple)):
            return set()
        return {entry for entry in membership if isinstance(entry, str)}

    def _durable_promotion_link_is_recorded(self, item: BasketItem, *, opening: ProjectStore | None = None) -> bool:
        """Whether removing this item has to retire a durable promotion record.

        Identity decides, not the payload's claim keys.  A payload that still
        claims a promotion answers immediately -- that is the item this session
        persisted a link for, and asking the store again would only confirm it.
        A payload that no longer claims one is not evidence of anything: the id
        is what durable membership records, so membership is what is asked.
        """

        if not self._is_retrieval_promotion_item_id(item.id):
            return False
        if self._is_retrieval_promotion_item(item.id, item.payload):
            return True
        return item.id in self._durably_recorded_promotion_ids(opening=opening)

    def _durable_promotion_membership_ids(self, *, opening: ProjectStore | None = None) -> list[str]:
        """The promotion ids this session's basket currently claims.

        Membership is rewritten wholesale from this list, so an item the store
        already records as a promotion keeps its place in it even after its
        payload stops claiming one; otherwise an edit to a mutable payload would
        leave the promotion's lifecycle row named by nothing on restart.
        """

        recorded = self._durably_recorded_promotion_ids(opening=opening)
        return [
            item.id for item in self.state.basket.items
            if self._is_retrieval_promotion_item(item.id, item.payload)
            or item.id in recorded
        ]

    def _refuse_durable_promotion_write_when_load_degraded(self, operation: str) -> None:
        """Refuse durable promotion writes when this session could not read them.

        A degraded load means a read raised, so this session does not know what
        the durable records hold.  Membership here is rewritten from the basket
        in memory, and a basket missing records that are merely unreadable right
        now would delete promotions that are perfectly intact — a moment's fault
        turned into permanent loss.  Writing only the lifecycle half instead
        leaves a row membership never names, which is invisible on every restart
        that follows.  Neither half is safe, so neither is written.

        Refusing leaves durable truth exactly as it was, which is what lets the
        next session that reads cleanly load it and clear the degradation.  The
        caller's in-memory rollback then hands back a basket the store still
        agrees with, and the fault reaches the user instead of being absorbed
        into an audit event nobody reads.

        A record the store *answered* about and this session could not use is
        the opposite case and is not covered here: that defect is already
        durable, so refusing would preserve it forever.  Those ids are left out
        of the basket, and the next durable write drops them from membership.
        """

        if not self._durable_basket_load_degraded:
            return
        self._record_audit_event(
            "retrieval.durable_basket_membership_write_suppressed",
            {"reason": "degraded_initial_load", "operation": operation},
        )
        raise RuntimeError(
            "durable basket promotion state could not be loaded for this session, "
            f"so refusing to {operation}; reopen the project once the store reads "
            "cleanly"
        )

    def _persist_durable_basket_item_link_and_membership(
        self, item: BasketItem, *, opening: ProjectStore | None = None,
    ) -> None:
        """Persist one promotion's link and the membership naming it, together.

        A promotion is durable only when both land: the lifecycle row carrying
        its provenance, and the membership list a restart reads to find the row
        at all.  Issued as two store calls they can be interrupted between them,
        leaving a row no membership names — invisible on restart and
        indistinguishable from an orphan.  The store applies them in one
        transaction, and applies its own guards to the pair, so a promotion
        whose source is already trashed is refused rather than half-recorded.
        """

        store = self._basket_store(opening)
        if store is None:
            return
        self._refuse_durable_promotion_write_when_load_degraded(
            "persist a promotion link"
        )
        metadata = self._durable_basket_item_metadata(item)
        envelope = metadata.get(_DURABLE_BASKET_ITEM_ENVELOPE_KEY)
        if not isinstance(envelope, dict) or not envelope.get("payload_persisted"):
            raise ValueError("basket item payload could not be durably persisted for promotion link")
        membership = self._durable_promotion_membership_ids(opening=opening)
        store.db.update_basket_lifecycle(
            item.id,
            self._durable_basket_item_link_status(item, opening=opening),
            metadata,
            retrieval_promotion=True,
            membership_key=_DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY,
            membership_value=membership,
        )
        self._stage_durable_promotion_basket_write(membership, admitted_item=item)

    def _stage_durable_promotion_basket_write(
        self, membership: list[str], *, admitted_item: BasketItem | None = None,
    ) -> None:
        basis = self._promotion_basket_write_basis()
        known = dict(basis.fingerprints) if basis is not None else {}
        if admitted_item is not None:
            known[admitted_item.id] = admitted_item.payload["promotion_item_fingerprint"]
        self._stage_promotion_basket_basis(_PromotionBasketBasis(
            _promotion_membership_digest(membership),
            {item_id: known[item_id] for item_id in membership if item_id in known},
        ))

    def _require_current_promotion_basket_basis(
        self, item_id: str | None, *, operation: str, incoming_item: BasketItem | None = None,
        opening: ProjectStore | None = None,
    ) -> str | None:
        """Check reviewed promotions, returning the following ID for an exact retry."""
        db = self._basket_store(opening).db
        basis = self._promotion_basket_write_basis()
        membership = db.get_project_metadata(_DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY)
        refusal = f"Basket changed in another session; reopen the project before {operation} an item."
        if basis is None or _promotion_membership_digest(membership) != basis.membership_digest:
            raise RuntimeError(refusal)
        expected_ids = list(basis.fingerprints)
        next_promotion_id = None
        required_metadata = None
        live_ids = self._durable_promotion_membership_ids(opening=opening)
        if live_ids != expected_ids:
            # An exact retry may restore its missing live item, in its durable
            # order, when the authenticated membership and offer still agree.
            if (
                incoming_item is None
                or incoming_item.id not in basis.fingerprints
                or membership != expected_ids
                or live_ids != [expected_id for expected_id in expected_ids if expected_id != incoming_item.id]
            ):
                raise RuntimeError(refusal)
            item_id = incoming_item.id
            required_metadata = self._durable_basket_item_metadata(incoming_item)
            following_ids = expected_ids[expected_ids.index(item_id) + 1:]
            next_promotion_id = next(iter(following_ids), None)
        if item_id is None:
            return None
        anchor = db.get_basket_lifecycle_metadata_anchor(item_id, retrieval_promotion=True)
        envelope = anchor.get(_DURABLE_BASKET_ITEM_ENVELOPE_KEY) if anchor is not None else None
        payload = envelope.get("payload") if isinstance(envelope, dict) else None
        fingerprint = basis.fingerprints.get(item_id)
        if not fingerprint or not isinstance(payload, dict) or payload.get("promotion_item_fingerprint") != fingerprint:
            raise RuntimeError(refusal)
        if required_metadata is not None:
            current = db.get_basket_lifecycle(item_id, retrieval_promotion=True)
            if (
                anchor != required_metadata
                or current is None
                or "status_anomaly" in current
                or "metadata_anomaly" in current
                or current.get("metadata") != required_metadata
            ):
                raise RuntimeError(refusal)
        return next_promotion_id

    def _manual_basket_items_for_add(
        self, incoming_id: str, *, opening: ProjectStore | None = None,
    ) -> list[BasketItem]:
        """Keep independently proven peer replacements and appends in order."""
        live = self.state.basket.items
        store = self._basket_store(opening)
        if store is None or self._manual_basket_load_degraded or self._durable_basket_load_degraded:
            return live
        db = store.db
        transaction_mode = getattr(db, "current_transaction_mode", None)
        if not callable(transaction_mode) or transaction_mode() != "write":
            return live
        manual = db.get_manual_basket_snapshot()
        basis = self._manual_basket_write_basis()
        if (
            live
            and isinstance(manual, dict)
            and type(manual.get("schema_version")) is int
            and manual == {"schema_version": 1, "items": []}
            and db.get_project_metadata(_DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY) == []
        ):
            # An explicit authenticated clear supersedes stale live membership.
            return []
        if basis is None:
            return live
        current = self._decode_manual_basket_items(manual)
        current_basis = self._manual_basket_row_digests(dataclasses.asdict(item) for item in current)
        basis_ids = list(basis)
        current_ids = list(current_basis)
        if current_basis == basis and current_ids == basis_ids:
            return live

        peer_suffix = current_ids[len(basis_ids):]
        changed = {key for key, digest in current_basis.items() if digest != basis.get(key)}
        promotions = db.get_project_metadata(_DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY)
        promotion_ids = [item.id for item in live if self._is_retrieval_promotion_item(item.id, item.payload)]
        local = [item for item in live if item.id not in promotion_ids]
        locally_changed = self._manual_basket_row_digests(dataclasses.asdict(item) for item in local if item.id in changed)
        if (
            current_ids[:len(basis_ids)] != basis_ids
            or [item.id for item in local] != basis_ids
            or (promotions if promotions is not None else []) != promotion_ids
            or set(promotion_ids).intersection(peer_suffix)
            or incoming_id in changed
            or any(digest != basis.get(key) for key, digest in locally_changed.items())
        ):
            raise RuntimeError("Basket changed in another session; reopen the project before adding an item.")
        # Deduplication is selection-only. Only a new admission publishes a reconciled snapshot.
        if any(item.id == incoming_id for item in live):
            return live
        replacements = {
            item.id: self._project_manual_basket_source(item, opening=opening) for item in current if item.id in changed
        }
        return [
            *(replacements.get(item.id, item) for item in live),
            *(replacements[item_id] for item_id in peer_suffix),
        ]

    def _require_current_manual_basket_basis(self, *, opening: ProjectStore | None = None) -> None:
        """Refuse a named Remove whose loaded manual rows differ from the locked snapshot."""
        current = self._decode_manual_basket_items(self._basket_store(opening).db.get_manual_basket_snapshot())
        current_basis = self._manual_basket_row_digests(dataclasses.asdict(item) for item in current)
        basis = self._manual_basket_write_basis()
        if basis is None or tuple(current_basis.items()) != tuple(basis.items()):
            raise RuntimeError("Basket changed in another session; reopen the project before removing an item.")

    def _manual_basket_snapshot(self, *, opening: ProjectStore | None = None) -> dict[str, Any]:
        """Persist ordinary basket content only in the encrypted project snapshot."""
        if self._manual_basket_load_degraded:
            raise RuntimeError(
                "Manual basket state could not be loaded; reopen the project before changing it"
            )
        recorded_promotions = self._durably_recorded_promotion_ids(opening=opening)
        items = [
            dataclasses.asdict(item) for item in self.state.basket.items
            if item.id not in recorded_promotions
            and not self._is_retrieval_promotion_item(item.id, item.payload)
        ]
        snapshot = {"schema_version": 1, "items": items}
        # Refuse lossy/non-JSON payloads before changing durable or live state.
        if json.loads(json.dumps(snapshot, allow_nan=False)) != snapshot:
            raise ValueError("Manual basket payload cannot be persisted losslessly")
        return snapshot

    @staticmethod
    def _manual_basket_row_digests(rows: Iterable[dict[str, Any]]) -> dict[str, bytes]:
        # Keep an ordered basis without holding a second copy of the captured text.
        return {
            row["id"]: hashlib.sha256(json.dumps(row, sort_keys=True).encode("ascii")).digest()
            for row in rows
        }

    def _save_manual_basket_items(self, *, opening: ProjectStore | None = None) -> None:
        snapshot = self._manual_basket_snapshot(opening=opening)
        basis = self._manual_basket_row_digests(snapshot["items"])
        self._basket_store(opening).db.save_manual_basket_snapshot(snapshot)
        self._stage_manual_basket_basis(basis)

    def _load_manual_basket_items(self) -> list[BasketItem]:
        """Read the manual basket for a basket load, degrading on failure.

        A malformed or unreadable snapshot is kept intact until a clean
        reopen: the load reads as empty and ``_manual_basket_load_degraded``
        is set, so manual basket writes refuse rather than overwrite it. Only
        the basket load decides the flag (it clears it first); a read made
        while context is assembled goes through _read_manual_basket_items and
        leaves the flag alone.
        """
        try:
            if self._project_store is None:
                return []
            items = self._decode_manual_basket_items(self._project_store.db.get_manual_basket_snapshot())
            projected = [self._project_manual_basket_source(item) for item in items]
            self._manual_basket_basis = self._manual_basket_row_digests(dataclasses.asdict(item) for item in items)
            return projected
        except Exception:
            self._manual_basket_load_degraded = True
            self._record_basket_source_state_unavailable(None, "manual_basket_read_failed")
            return []

    def _read_manual_basket_items(self, *, opening: ProjectStore | None = None) -> list[BasketItem]:
        """The saved manual basket items; raises when the snapshot is unreadable or invalid."""
        store = self._basket_store(opening)
        if store is None:
            return []
        items = self._decode_manual_basket_items(store.db.get_manual_basket_snapshot())
        return [self._project_manual_basket_source(item, opening=opening) for item in items]

    def _decode_manual_basket_items(self, snapshot: object) -> list[BasketItem]:
        if snapshot is None:
            return []
        if (
            not isinstance(snapshot, dict)
            or type(snapshot.get("schema_version")) is not int
            or snapshot["schema_version"] != 1
            or not isinstance(snapshot.get("items"), list)
        ):
            raise ValueError("Invalid manual basket snapshot")
        items = []
        seen = set()
        for row in snapshot["items"]:
            if not isinstance(row, dict) or set(row) != {"id", "item_type", "label", "payload"}:
                raise ValueError("Invalid manual basket item")
            if (
                any(
                    not isinstance(row[key], str) or not row[key].strip() or "\x00" in row[key]
                    for key in ("id", "item_type", "label")
                )
                or not isinstance(row["payload"], dict)
            ):
                raise ValueError("Invalid manual basket item fields")
            item = BasketItem(**row)
            if item.id in seen or self._is_retrieval_promotion_item(item.id, item.payload):
                raise ValueError("Invalid manual basket identity")
            seen.add(item.id)
            items.append(item)
        return items

    def _project_manual_basket_source(self, item: BasketItem, *, opening: ProjectStore | None = None) -> BasketItem:
        source_id = self._basket_item_source_document_id(item.payload)
        if not source_id:
            return item
        db = self._basket_store(opening).db
        with db.store_transaction(readonly=True):
            deletion_state = self._manual_basket_source_state(item, source_id, opening=opening)
            source_status = _REMOVED_SOURCE_STATUS_BY_DELETION_STATE.get(deletion_state)
            if deletion_state == "deletion_state_anomaly":
                source_status = "source_unavailable"
            if deletion_state == "active":
                saved_status = item.payload.get("source_status") or "current"
                if saved_status == "trashed":
                    source_status = "restored"
                elif saved_status in ("current", "restored") and self._source_version_postdates_capture(db, item, source_id):
                    source_status = "changed"
        if source_status:
            return dataclasses.replace(item, payload={**item.payload, "source_status": source_status})
        return item

    @staticmethod
    def _source_version_postdates_capture(db: TrustStoreDB, item: BasketItem, source_id: str) -> bool:
        """Compare a dated manual capture with the saved head of its bound source."""
        bound_at = item.payload.get("source_reference_at") or item.payload.get("captured_at")
        if not isinstance(bound_at, str) or (captured := parse_iso_timestamp(bound_at)) is None:
            return False
        document_id = db.resolve_basket_capture_document_id(source_id, bound_at)
        if document_id is None:
            return False
        head = db.get_latest_document_version_for_document(document_id)
        updated = parse_iso_timestamp(head["created_at"]) if head is not None else None
        return updated is not None and updated > captured

    def _retire_durable_retrieval_promotions(
        self, retired_item_ids: list[str], *, persist_manual: bool = False, opening: ProjectStore | None = None,
    ) -> None:
        """Rewrite promotion membership and retire lifecycle rows in one transaction.

        Removing promotions touches two durable records, and a caller that
        restores its in-memory basket after a failure is claiming both are
        untouched.  The store applies them together, so that claim holds: either
        membership and the named lifecycle rows all changed, or none of them
        did.
        """

        store = self._basket_store(opening)
        if store is None:
            return
        self._refuse_durable_promotion_write_when_load_degraded(
            "retire promotion links"
        )
        membership = self._durable_promotion_membership_ids(opening=opening)
        store.db.retire_basket_lifecycles_with_membership(
            membership_key=_DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY,
            membership_value=membership,
            retired_basket_item_ids=retired_item_ids,
            **({"manual_basket_snapshot": self._manual_basket_snapshot(opening=opening)} if persist_manual else {}),
        )
        self._stage_durable_promotion_basket_write(membership)

    def _load_durable_basket_state(self) -> BasketState:
        """Rebuild manual items and independently validated retrieval promotions.

        Two kinds of imperfect load happen here, and they are handled apart so
        a degraded session can recover:

        - **The store could not answer** — the membership read or a lifecycle
          read raised.  This session cannot tell what those records hold, so
          ``_durable_basket_load_degraded`` is set and its durable promotion
          writes refuse; rewriting membership from a basket missing merely
          unreadable records would delete them for good.
        - **The store answered and the answer is unusable** — an entry that is
          not a promotion id, a duplicate promotion id, or a lifecycle record that is absent, anomalous or
          fails validation.  That defect is already durable, and refusing to
          write would preserve it for the life of the project.  Those ids are
          left out of the basket, so the next durable write drops them from
          membership; that write is the repair, and the audit event below names
          what it will drop.

        The flag describes this load and nothing older, so it is cleared first:
        a session that reads cleanly is not degraded by what an earlier one
        could not read.  That is what makes the state recoverable — the fault
        has to still be there for the degradation to still be there.
        """

        self._durable_basket_load_degraded = False
        self._manual_basket_load_degraded = False
        self._manual_basket_basis = None
        self._promotion_basket_basis = None
        manual_items = self._load_manual_basket_items()
        if self._project_store is None:
            return BasketState()
        try:
            item_ids = self._project_store.db.get_project_metadata(
                _DURABLE_RETRIEVAL_PROMOTION_MEMBERSHIP_KEY
            )
        except Exception:
            # A damaged or locked store must not take the whole project down on
            # open.  Degrade to an empty promotion basket and name the fault,
            # exactly as the per-item lifecycle read below does.
            self._durable_basket_load_degraded = True
            self._record_basket_source_state_unavailable(
                None, "promotion_membership_read_failed"
            )
            return BasketState(items=manual_items)
        membership_digest = _promotion_membership_digest(item_ids)
        fingerprints: dict[str, str] = {}
        items: list[BasketItem] = []
        unusable_item_ids: list[str] = []
        unusable_entry_count = 0

        def unusable(entry: object) -> None:
            nonlocal unusable_entry_count
            unusable_entry_count += 1
            if isinstance(entry, str):
                unusable_item_ids.append(entry)

        if not isinstance(item_ids, (list, tuple)):
            if item_ids is not None:
                unusable(item_ids)
            item_ids = ()
        seen_item_ids: set[str] = set()
        for item_id in item_ids:
            if not isinstance(item_id, str) or not self._is_retrieval_promotion_item_id(item_id):
                unusable(item_id)
                continue
            if item_id in seen_item_ids:
                unusable(item_id)
                continue
            seen_item_ids.add(item_id)
            try:
                lifecycle = self._project_store.db.get_basket_lifecycle(
                    item_id, retrieval_promotion=True
                )
            except Exception:
                self._durable_basket_load_degraded = True
                self._record_basket_source_state_unavailable(item_id, "lifecycle_read_failed")
                continue
            if lifecycle is None or "metadata_anomaly" in lifecycle or "status_anomaly" in lifecycle:
                unusable(item_id)
                continue
            metadata = lifecycle.get("metadata")
            lifecycle_status = lifecycle.get("status")
            if not isinstance(metadata, dict) or not isinstance(lifecycle_status, str):
                unusable(item_id)
                continue
            item = self._basket_item_from_durable_metadata(item_id, metadata, lifecycle_status)
            if item is not None:
                items.append(item)
                fingerprints[item_id] = item.payload["promotion_item_fingerprint"]
            else:
                unusable(item_id)
        if unusable_entry_count:
            # Membership names these and this session cannot use them, so the
            # next durable write will stop naming them.  Say so before it does:
            # a durable record leaving the project's membership is not something
            # to discover from a diff of two audit trails.
            self._record_audit_event(
                "retrieval.durable_basket_membership_unusable_entries",
                {
                    "basket_item_ids": unusable_item_ids,
                    "unusable_entry_count": unusable_entry_count,
                },
            )
        if any(item.id in seen_item_ids for item in manual_items):
            self._manual_basket_load_degraded = True
            self._record_basket_source_state_unavailable(None, "manual_promotion_identity_collision")
        if not self._durable_basket_load_degraded:
            self._promotion_basket_basis = _PromotionBasketBasis(membership_digest, fingerprints)
        return BasketState(
            items=items + [item for item in manual_items if item.id not in seen_item_ids]
        )
