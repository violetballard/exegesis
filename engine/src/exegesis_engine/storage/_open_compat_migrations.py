"""Compatibility migrations the schema bootstrap runs while a project opens.

Three of the four domain migrations sequenced by
:class:`~exegesis_engine.storage.schema_bootstrap.TrustStoreSchemaBootstrap`
live here.  Each runs on the connection it is handed, inside the caller's
open transaction, and names every store step it still needs as an explicit
port instead of reaching back into ``TrustStoreDB``:

====================================  =====================================  ==========================
migration                             effect                                 store ports
====================================  =====================================  ==========================
``tombstone_legacy_instruction_       one ``tombstoned`` placeholder row     link reader, message
links``                               per linked instruction id that has     reader, row insert, clock
                                      no ``instruction_messages`` row       and origin rule
``materialize_legacy_a2ui_action_     pending repairs from legacy audit      clock
reconciliations``                     events into
                                      ``a2ui_action_reconciliations``; every
                                      inspected event id recorded once
``migrate_legacy_basket_source_       label-based ``source_document_id``     ``BasketSourceMigration
document_ids``                        references in lifecycle events, then   Ports``
                                      items, rebound to immutable document
                                      ids or quarantined as ``needs_review``
====================================  =====================================  ==========================

The fourth, the legacy causal-envelope migration, stays on the store: its
stages own a savepoint and the system MAC, and its pure rules already live in
``_legacy_causal_migration``.

Nothing here opens a connection, reads a key, takes a lock or reads the clock
directly.  ``TrustStoreDB`` builds the ports from its own bound methods on
every call, so a patched store method or ``sqlite_store.datetime`` still takes
effect.  The SQL text, statement order, JSON encoding and clock-call positions
are the store's, moved unchanged.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable, NamedTuple

from exegesis_engine.storage import _label_chronology as _chronology
from exegesis_engine.storage._store_vocabulary import (
    BASKET_LIFECYCLE_EVENT_STATUSES as _BASKET_LIFECYCLE_EVENT_STATUSES,
    BASKET_LIFECYCLE_STATUSES as _BASKET_LIFECYCLE_STATUSES,
)


def tombstone_legacy_instruction_links(
    conn: sqlite3.Connection,
    *,
    instruction_links: Callable[[sqlite3.Connection], list[dict[str, Any]]],
    instruction_message: Callable[[sqlite3.Connection, str], dict[str, Any] | None],
    insert_instruction_message_row: Callable[..., None],
    link_event_origin: Callable[[object], str],
    utc_now_iso: Callable[[], str],
) -> None:
    """Give pre-content instruction links an explicit, non-dispatchable tombstone."""
    for link in instruction_links(conn):
        instruction_message_id = link["instruction_message_id"]
        if instruction_message(
            conn,
            instruction_message_id,
        ) is not None:
            continue
        origin = link_event_origin(link["event_type"])
        timestamp = link["timestamp"] or utc_now_iso()
        insert_instruction_message_row(
            conn,
            instruction_message_id=instruction_message_id,
            session_id=link["session_id"],
            message_version=link["message_version"],
            message_hash=link["message_hash"],
            display_text="[Legacy instruction content unavailable]",
            origin=origin,
            action_id=link["action_id"],
            created_at=timestamp,
            tombstoned_at=timestamp,
        )


def materialize_legacy_a2ui_action_reconciliations(
    conn: sqlite3.Connection,
    *,
    utc_now_iso: Callable[[], str],
) -> None:
    """Materialize unresolved pre-table reconciliation audit records once.

    Earlier stores kept raw generated identifiers in the audit payload.  The
    operational table replaced that contract so identifiers can remain out
    of current audit events.  Record each legacy event processed to prevent
    a resolved repair from being re-queued on every later project open.
    """
    rows = conn.execute(
        """
        SELECT event_id, event_type, timestamp, payload
        FROM audit_provenance
        WHERE event_type IN (
            'a2ui_surface_action_reconciliation_pending',
            'a2ui_surface_action_reconciled'
        )
          AND event_id NOT IN (
            SELECT event_id FROM a2ui_legacy_audit_reconciliation_events
        )
        ORDER BY timestamp ASC, event_id ASC
        """
    ).fetchall()
    pending: dict[tuple[str, str], tuple[str, str]] = {}
    # This scan is a one-time compatibility boundary.  Current audit
    # records intentionally store only redacted identifier hashes, and
    # malformed historical payloads cannot be materialized either.  They
    # still must be recorded as inspected so every later connection does
    # not parse the same non-actionable event again.
    processed_event_ids = [event_id for event_id, *_ in rows]
    for event_id, event_type, timestamp, payload_str in rows:
        try:
            payload = json.loads(payload_str or "{}")
        except json.JSONDecodeError:
            payload = {}
        candidate_id = payload.get("candidate_id") if isinstance(payload, dict) else None
        action_id = payload.get("action_id") if isinstance(payload, dict) else None
        if not all(isinstance(value, str) and value for value in (candidate_id, action_id)):
            continue
        key = (candidate_id, action_id)
        if event_type == "a2ui_surface_action_reconciliation_pending":
            queued_at = timestamp if isinstance(timestamp, str) and timestamp else utc_now_iso()
            pending[key] = ("legacy_audit_event", queued_at)
        else:
            pending.pop(key, None)
    for (candidate_id, action_id), (failure_type, queued_at) in pending.items():
        conn.execute(
            """
            INSERT OR IGNORE INTO a2ui_action_reconciliations
                (candidate_id, action_id, failure_type, queued_at)
            VALUES (?, ?, ?, ?)
            """,
            (candidate_id, action_id, failure_type, queued_at),
        )
    conn.executemany(
        "INSERT OR IGNORE INTO a2ui_legacy_audit_reconciliation_events (event_id) VALUES (?)",
        ((event_id,) for event_id in processed_event_ids),
    )


class BasketSourceMigrationPorts(NamedTuple):
    """Store reads, rules and the one writer the basket source migration uses.

    Every read takes the migration's connection, so the whole migration sees
    one snapshot; ``record_basket_lifecycle`` is the store's ordinary
    lifecycle writer (event row, projection and its audit), used only for
    quarantines.
    """

    safe_lifecycle_metadata: Callable[[object], dict[str, Any]]
    earliest_lifecycle_event_ts: Callable[
        [sqlite3.Connection, str, str, str | None], str | None
    ]
    resolve_legacy_label_chronology: Callable[
        [sqlite3.Connection, str, object], _chronology.LegacyLabelResolution
    ]
    exact_basket_source_identity: Callable[
        [sqlite3.Connection, str, object, object], str | None
    ]
    basket_event_source_owner_evidence: Callable[
        [sqlite3.Connection, str, str, str], tuple[set[str], set[str]]
    ]
    prior_basket_lifecycle_events: Callable[
        [sqlite3.Connection, str, str], tuple[_chronology.PriorLifecycleEvent, ...]
    ]
    record_basket_lifecycle: Callable[..., Any]
    utc_now_iso: Callable[[], str]


def migrate_legacy_basket_source_document_ids(
    conn: sqlite3.Connection, ports: BasketSourceMigrationPorts
) -> None:
    """Migrate legacy label-based source_document_id entries in basket metadata to immutable document IDs."""
    now_str = ports.utc_now_iso()

    # Step 1: Resolve historical lifecycle-event references independently
    # before top-level item migration, using each event's own timestamp.
    event_rows = conn.execute(
        "SELECT event_id, basket_item_id, identity_scope, created_at, metadata, status "
        "FROM basket_lifecycle_events WHERE metadata IS NOT NULL AND metadata != ''"
    ).fetchall()

    for (
        event_id,
        basket_item_id,
        identity_scope,
        ev_created_at,
        ev_meta_raw,
        ev_status,
    ) in event_rows:
        if ev_status == "needs_review":
            continue
        ev_meta = ports.safe_lifecycle_metadata(ev_meta_raw)
        if _chronology.lifecycle_event_is_quarantined(ev_status, ev_meta):
            continue
        ev_source_id = ev_meta.get("source_document_id")
        if not isinstance(ev_source_id, str) or not ev_source_id.strip():
            continue

        ev_ts = _chronology.legacy_capture_timestamp(ev_meta, ev_created_at)

        exact_source_row = conn.execute(
            "SELECT deletion_state FROM documents WHERE document_id = ?",
            (ev_source_id,),
        ).fetchone()
        if (
            ev_status == "source_deleted"
            and exact_source_row is not None
            and exact_source_row[0] == "permanently_deleted"
        ):
            continue

        ev_resolution = ports.resolve_legacy_label_chronology(
            conn, ev_source_id, ev_ts
        )
        ev_resolved_doc_id = ev_resolution.document_id
        ev_is_ambiguous = ev_resolution.outcome == "ambiguous"
        if ev_resolved_doc_id and ev_resolved_doc_id != ev_source_id:
            ev_meta["source_document_id"] = ev_resolved_doc_id
            conn.execute(
                "UPDATE basket_lifecycle_events SET metadata = ? "
                "WHERE event_id = ? AND identity_scope = ?",
                (json.dumps(ev_meta), event_id, identity_scope),
            )
        elif ev_is_ambiguous and ev_meta.get("needs_review") is not True:
            ev_meta["needs_review"] = True
            conn.execute(
                "UPDATE basket_lifecycle_events SET metadata = ? "
                "WHERE event_id = ? AND identity_scope = ?",
                (json.dumps(ev_meta), event_id, identity_scope),
            )

    # Step 2: Migrate top-level basket_lifecycle records.
    rows = conn.execute(
        "SELECT basket_item_id, identity_scope, status, metadata, updated_at "
        "FROM basket_lifecycle WHERE metadata IS NOT NULL AND metadata != ''"
    ).fetchall()
    pending_item_updates: list[tuple[str, str, str, str]] = []
    pending_item_quarantines: list[
        tuple[str, str, str, dict[str, Any]]
    ] = []
    pending_item_deletions: list[tuple[str, str]] = []

    for basket_item_id, identity_scope, status, metadata_raw, updated_at in rows:
        safe_metadata = ports.safe_lifecycle_metadata(metadata_raw)
        original_metadata = dict(safe_metadata)
        source_document_id = safe_metadata.get("source_document_id")
        if not isinstance(source_document_id, str) or not source_document_id.strip():
            continue

        item_ts = ports.earliest_lifecycle_event_ts(
            conn,
            basket_item_id,
            identity_scope,
            source_document_id,
        )
        if not item_ts:
            item_ts = _chronology.legacy_capture_timestamp(safe_metadata, updated_at)

        canonical_source_id = ports.exact_basket_source_identity(
            conn, source_document_id, item_ts, status
        )
        event_exact_docs, unrelated_event_exact_docs = (
            ports.basket_event_source_owner_evidence(
                conn, basket_item_id, identity_scope, source_document_id
            )
        )

        item_resolution = _chronology.basket_item_source_precedence(
            canonical_source_id, event_exact_docs, unrelated_event_exact_docs
        )
        if item_resolution is None:
            item_resolution = ports.resolve_legacy_label_chronology(
                conn, source_document_id, item_ts
            )
        resolved_doc_id = item_resolution.document_id
        is_ambiguous = item_resolution.outcome == "ambiguous"

        if resolved_doc_id:
            metadata_flagged = safe_metadata.get("needs_review") is True
            prior_events: tuple[_chronology.PriorLifecycleEvent, ...] = ()
            if _chronology.review_recovery_needs_prior_events(status, metadata_flagged):
                prior_events = ports.prior_basket_lifecycle_events(
                    conn, basket_item_id, identity_scope
                )
            recovery = _chronology.resolved_item_review_recovery(
                status,
                metadata_flagged,
                prior_events,
                _BASKET_LIFECYCLE_EVENT_STATUSES,
            )
            target_status = recovery.target_status
            if recovery.marker == "set":
                safe_metadata["needs_review"] = True
            elif recovery.marker == "clear":
                safe_metadata.pop("needs_review", None)

            if target_status == "removed" or target_status not in _BASKET_LIFECYCLE_STATUSES:
                pending_item_deletions.append((basket_item_id, identity_scope))
            else:
                old_source_id = original_metadata.get("source_document_id")
                needs_update = (
                    old_source_id != resolved_doc_id
                    or status != target_status
                    or original_metadata != safe_metadata
                )
                if needs_update:
                    safe_metadata["source_document_id"] = resolved_doc_id
                    new_metadata_str = json.dumps(safe_metadata)
                    pending_item_updates.append(
                        (
                            basket_item_id,
                            identity_scope,
                            target_status,
                            new_metadata_str,
                        )
                    )
        elif is_ambiguous or resolved_doc_id is None:
            quarantine = _chronology.unresolved_item_quarantine(
                status, safe_metadata, item_ts
            )
            if quarantine is None:
                continue
            safe_metadata["needs_review"] = True
            if quarantine.capture_stamp is not None:
                safe_metadata["created_at"] = quarantine.capture_stamp
            pending_item_quarantines.append(
                (basket_item_id, identity_scope, "needs_review", safe_metadata)
            )

    # Step 3: Commit queued updates
    for basket_item_id, identity_scope in pending_item_deletions:
        conn.execute(
            "DELETE FROM basket_lifecycle "
            "WHERE basket_item_id = ? AND identity_scope = ?",
            (basket_item_id, identity_scope),
        )

    for (
        basket_item_id,
        identity_scope,
        target_status,
        new_metadata_str,
    ) in pending_item_updates:
        conn.execute(
            "UPDATE basket_lifecycle SET status = ?, metadata = ? "
            "WHERE basket_item_id = ? AND identity_scope = ?",
            (target_status, new_metadata_str, basket_item_id, identity_scope),
        )

    for (
        basket_item_id,
        identity_scope,
        q_status,
        q_metadata,
    ) in pending_item_quarantines:
        ports.record_basket_lifecycle(
            conn,
            basket_item_id,
            q_status,
            q_metadata,
            now_str,
            identity_scope=identity_scope,
        )
