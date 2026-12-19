"""Schema bootstrap for an already-open trust-store connection.

``TrustStoreDB`` owns the connection, its encryption, locks and caches, and
calls :meth:`TrustStoreSchemaBootstrap.apply` while opening a project.  This
module owns only table and column evolution on the connection it is handed.
The domain migrations that must run between those steps stay on the store and
arrive as explicit hooks, so their position in the sequence is visible here.

The phase bodies keep their DDL text byte-for-byte: SQLite stores each CREATE
statement verbatim in ``sqlite_master``, so the statements are not re-indented.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable, NamedTuple


BASKET_SOURCE_DOCUMENT_IDS_MIGRATION = "basket_source_document_ids_v1"
LEGACY_CAUSAL_MUTATION_ENVELOPES_MIGRATION = "legacy_causal_mutation_envelopes_v1"


class TrustStoreSchemaHooks(NamedTuple):
    """Store-owned steps the schema bootstrap sequences but does not implement."""

    decode_version_parent_ids: Callable[[Any], list[str]]
    support_source_status: Callable[[object], str | None]
    migrate_instruction_message_tombstones: Callable[[sqlite3.Connection], None]
    migrate_a2ui_action_reconciliations: Callable[[sqlite3.Connection], None]
    migrate_basket_source_document_ids: Callable[[sqlite3.Connection], None]
    # Runs the legacy causal-envelope migration and raises the store's open
    # error when it fails; the bootstrap only decides whether it is due.
    migrate_legacy_causal_envelopes: Callable[[sqlite3.Connection], None]
    utc_now_iso: Callable[[], str]


class TrustStoreSchemaBootstrap:
    """Apply the ordered schema phases to one existing connection."""

    def __init__(self, hooks: TrustStoreSchemaHooks) -> None:
        self._hooks = hooks

    def apply(self, conn: sqlite3.Connection) -> None:
        """Run every phase in its fixed order; the order is part of the contract."""
        self._documents(conn)
        self._document_versions(conn)
        self._blocks_anchors_and_lineage(conn)
        self._basket_lifecycle(conn)
        self._indexing_queue(conn)
        self._support_bundles(conn)
        self._audit_provenance(conn)
        self._instruction_messages(conn)
        self._hooks.migrate_instruction_message_tombstones(conn)
        self._a2ui_reconciliations(conn)
        self._hooks.migrate_a2ui_action_reconciliations(conn)
        self._schema_migrations(conn)
        if not self._migration_applied(conn, BASKET_SOURCE_DOCUMENT_IDS_MIGRATION):
            self._hooks.migrate_basket_source_document_ids(conn)
            self._record_migration(conn, BASKET_SOURCE_DOCUMENT_IDS_MIGRATION)
        self._mutation_roots_model_runs_and_proposals(conn)
        self._device_identity_and_entitlements(conn)
        self._pending_mutation_events(conn)
        if not self._migration_applied(conn, LEGACY_CAUSAL_MUTATION_ENVELOPES_MIGRATION):
            self._hooks.migrate_legacy_causal_envelopes(conn)

    @staticmethod
    def _migration_applied(conn: sqlite3.Connection, migration_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id = ?", (migration_id,)
        ).fetchone() is not None

    def _record_migration(self, conn: sqlite3.Connection, migration_id: str) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO schema_migrations (migration_id, applied_at) VALUES (?, ?)",
            (migration_id, self._hooks.utc_now_iso()),
        )

    def _documents(self, conn: sqlite3.Connection) -> None:
        """Project metadata, documents and the label history table."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS project_metadata (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS documents (
                document_id TEXT PRIMARY KEY,
                label TEXT,
                previous_label TEXT DEFAULT '',
                item_type TEXT,
                content TEXT,
                is_deleted INTEGER DEFAULT 0,
                deletion_state TEXT DEFAULT 'active',
                created_at TEXT,
                updated_at TEXT,
                is_reused INTEGER DEFAULT 0,
                causal_head_event_id TEXT DEFAULT NULL
            )
        """)
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(documents)").fetchall()
        }
        if "deletion_state" not in columns:
            conn.execute("ALTER TABLE documents ADD COLUMN deletion_state TEXT DEFAULT 'active'")
            conn.execute(
                """
                UPDATE documents
                SET deletion_state = CASE
                    WHEN is_deleted = 1 THEN 'permanently_deleted'
                    ELSE 'active'
                END
                """
            )
        if "previous_label" not in columns:
            conn.execute("ALTER TABLE documents ADD COLUMN previous_label TEXT DEFAULT ''")
        if "is_reused" not in columns:
            conn.execute("ALTER TABLE documents ADD COLUMN is_reused INTEGER DEFAULT 0")
            conn.execute(
                "UPDATE documents SET is_reused = 1 WHERE is_reused = 0 AND document_id GLOB '*_reuse_[0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F][0-9a-fA-F]'"
            )
        if "causal_head_event_id" not in columns:
            conn.execute("ALTER TABLE documents ADD COLUMN causal_head_event_id TEXT DEFAULT NULL")
        if "item_type" not in columns:
            conn.execute("ALTER TABLE documents ADD COLUMN item_type TEXT")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS document_label_history (
                history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id TEXT NOT NULL,
                label TEXT NOT NULL,
                acquired_at TEXT,
                superseded_at TEXT NOT NULL
            )
        """)
        table_info = conn.execute("PRAGMA table_info(document_label_history)").fetchall()
        col_names = {row[1] for row in table_info}
        if "history_id" not in col_names or "acquired_at" not in col_names:
            conn.execute("""
                CREATE TABLE document_label_history_new (
                    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    document_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    acquired_at TEXT,
                    superseded_at TEXT NOT NULL
                )
            """)
            if col_names:
                conn.execute("""
                    INSERT INTO document_label_history_new (document_id, label, acquired_at, superseded_at)
                    SELECT document_id, label, NULL, superseded_at FROM document_label_history ORDER BY rowid ASC
                """)
                conn.execute("DROP TABLE document_label_history")
            conn.execute("ALTER TABLE document_label_history_new RENAME TO document_label_history")

    def _document_versions(self, conn: sqlite3.Connection) -> None:
        """Document versions, recovered ancestry and the persisted sequence."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS document_versions (
                version_id TEXT PRIMARY KEY,
                document_id TEXT,
                content TEXT,
                created_at TEXT,
                metadata TEXT,
                version_sequence INTEGER NOT NULL DEFAULT 0,
                parent_version_ids TEXT NOT NULL DEFAULT '[]'
            )
        """)
        version_columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(document_versions)").fetchall()
        }
        if "version_sequence" not in version_columns:
            conn.execute(
                "ALTER TABLE document_versions "
                "ADD COLUMN version_sequence INTEGER NOT NULL DEFAULT 0"
            )
        if "parent_version_ids" not in version_columns:
            conn.execute(
                "ALTER TABLE document_versions "
                "ADD COLUMN parent_version_ids TEXT NOT NULL DEFAULT '[]'"
            )
            # Older metadata may omit ancestry. Prefer the first canonical
            # version-producing event; repeated writes can reuse a version ID.
            ancestry_by_version: dict[str, list[str]] = {}
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_provenance'").fetchone():
                for (raw_payload,) in conn.execute(
                    "SELECT payload FROM audit_provenance WHERE event_type IN ('document.written', 'document.renamed') ORDER BY rowid"
                ).fetchall():
                    try:
                        event_payload = json.loads(raw_payload)
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(event_payload, dict) or event_payload.get("canonical_storage_mutation") is not True:
                        continue
                    version = event_payload.get("resulting_version_id") or event_payload.get("version_id")
                    parents = self._hooks.decode_version_parent_ids(event_payload.get("parent_version_ids"))
                    if isinstance(version, str) and version not in parents:
                        ancestry_by_version.setdefault(version, parents)
            for vid, metadata_raw in conn.execute(
                "SELECT version_id, metadata FROM document_versions"
            ).fetchall():
                try:
                    metadata = json.loads(metadata_raw) if isinstance(metadata_raw, str) else metadata_raw
                except (TypeError, ValueError):
                    metadata = None
                fallback = self._hooks.decode_version_parent_ids(
                    metadata.get("parent_version_ids") if isinstance(metadata, dict) else None
                )
                conn.execute(
                    "UPDATE document_versions SET parent_version_ids = ? WHERE version_id = ?",
                    (json.dumps(ancestry_by_version.get(vid, fallback)), vid),
                )
        # Older stores have no persisted tie-breaker.  Capture their existing
        # insertion order once into a real column, so later VACUUM/recovery
        # never needs to consult SQLite's implementation-defined rowid.
        unsequenced_rows = conn.execute(
            "SELECT version_id FROM document_versions "
            "WHERE version_sequence = 0 ORDER BY rowid ASC"
        ).fetchall()
        if unsequenced_rows:
            next_sequence = conn.execute(
                "SELECT COALESCE(MAX(version_sequence), 0) FROM document_versions"
            ).fetchone()[0]
            for (version_id,) in unsequenced_rows:
                next_sequence += 1
                conn.execute(
                    "UPDATE document_versions SET version_sequence = ? "
                    "WHERE version_id = ?",
                    (next_sequence, version_id),
                )

    def _blocks_anchors_and_lineage(self, conn: sqlite3.Connection) -> None:
        """Current and per-version blocks, anchors and segment lineage."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS document_blocks (
                block_id TEXT PRIMARY KEY,
                document_id TEXT,
                block_index INTEGER,
                content TEXT,
                metadata TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS document_version_blocks (
                version_id TEXT NOT NULL,
                document_id TEXT NOT NULL,
                block_id TEXT NOT NULL,
                block_index INTEGER NOT NULL,
                content TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY (version_id, block_index)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS segment_anchors (
                anchor_id TEXT PRIMARY KEY,
                document_id TEXT,
                start_char INTEGER,
                end_char INTEGER,
                content TEXT,
                metadata TEXT,
                needs_review INTEGER DEFAULT 0,
                spans TEXT
            )
        """)
        segment_anchor_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(segment_anchors)").fetchall()
        }
        if segment_anchor_columns and "spans" not in segment_anchor_columns:
            conn.execute("ALTER TABLE segment_anchors ADD COLUMN spans TEXT")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS document_segment_lineage (
                document_id TEXT PRIMARY KEY,
                version_id TEXT NOT NULL,
                spans TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS document_segment_lineage_versions (
                version_id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL,
                spans TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

    def _basket_lifecycle(self, conn: sqlite3.Connection) -> None:
        """Basket lifecycle state and events with their identity scope."""
        lifecycle_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(basket_lifecycle)").fetchall()
        }
        migrate_lifecycle_identity = bool(lifecycle_columns) and "identity_scope" not in lifecycle_columns
        if migrate_lifecycle_identity:
            conn.execute(
                "ALTER TABLE basket_lifecycle RENAME TO basket_lifecycle_legacy_identity"
            )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS basket_lifecycle (
                basket_item_id TEXT NOT NULL,
                identity_scope TEXT NOT NULL DEFAULT 'standard'
                    CHECK(identity_scope IN ('standard', 'retrieval_promotion')),
                status TEXT,
                metadata TEXT,
                updated_at TEXT,
                PRIMARY KEY (basket_item_id, identity_scope)
            )
        """)
        if migrate_lifecycle_identity:
            conn.execute("""
                INSERT INTO basket_lifecycle
                    (basket_item_id, identity_scope, status, metadata, updated_at)
                SELECT basket_item_id,
                       CASE
                         WHEN LOWER(basket_item_id) LIKE 'retrieval:%'
                          AND json_valid(metadata) = 1
                          AND json_type(metadata, '$.__exegesis_basket_item_v2__') = 'object'
                         THEN 'retrieval_promotion'
                         ELSE 'standard'
                       END,
                       status, metadata, updated_at
                FROM basket_lifecycle_legacy_identity
            """)
            conn.execute("DROP TABLE basket_lifecycle_legacy_identity")

        lifecycle_event_columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(basket_lifecycle_events)").fetchall()
        }
        migrate_lifecycle_event_identity = (
            bool(lifecycle_event_columns) and "identity_scope" not in lifecycle_event_columns
        )
        if migrate_lifecycle_event_identity:
            conn.execute(
                "ALTER TABLE basket_lifecycle_events "
                "RENAME TO basket_lifecycle_events_legacy_identity"
            )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS basket_lifecycle_events (
                event_id TEXT PRIMARY KEY,
                basket_item_id TEXT,
                identity_scope TEXT NOT NULL DEFAULT 'standard'
                    CHECK(identity_scope IN ('standard', 'retrieval_promotion')),
                status TEXT,
                metadata TEXT,
                created_at TEXT
            )
        """)
        if migrate_lifecycle_event_identity:
            conn.execute("""
                INSERT INTO basket_lifecycle_events
                    (event_id, basket_item_id, identity_scope, status, metadata, created_at)
                SELECT event_id, basket_item_id,
                       CASE
                         WHEN LOWER(basket_item_id) LIKE 'retrieval:%'
                          AND json_valid(metadata) = 1
                          AND json_type(metadata, '$.__exegesis_basket_item_v2__') = 'object'
                         THEN 'retrieval_promotion'
                         ELSE 'standard'
                       END,
                       status, metadata, created_at
                FROM basket_lifecycle_events_legacy_identity
            """)
            conn.execute("DROP TABLE basket_lifecycle_events_legacy_identity")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_basket_lifecycle_events_identity
            ON basket_lifecycle_events (basket_item_id, identity_scope, created_at)
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS basket_lifecycle_event_promotion_scope
            AFTER INSERT ON basket_lifecycle_events
            WHEN NEW.identity_scope = 'standard'
             AND LOWER(NEW.basket_item_id) LIKE 'retrieval:%'
             AND json_valid(NEW.metadata) = 1
             AND json_type(NEW.metadata, '$.__exegesis_basket_item_v2__') = 'object'
             AND EXISTS (
                SELECT 1 FROM basket_lifecycle
                WHERE basket_item_id = NEW.basket_item_id
                  AND identity_scope = 'retrieval_promotion'
             )
            BEGIN
                UPDATE basket_lifecycle_events
                SET identity_scope = 'retrieval_promotion'
                WHERE event_id = NEW.event_id;
            END
        """)

    def _indexing_queue(self, conn: sqlite3.Connection) -> None:
        """Indexing queue jobs, consumer-scoped claims and events."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS indexing_queue (
                job_id TEXT PRIMARY KEY,
                consumer TEXT,
                status TEXT,
                payload TEXT,
                revision INTEGER NOT NULL DEFAULT 1,
                claim_expires_at TEXT,
                claim_owner_pid INTEGER,
                updated_at TEXT
            )
        """)
        indexing_queue_columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(indexing_queue)").fetchall()
        }
        if "revision" not in indexing_queue_columns:
            conn.execute(
                "ALTER TABLE indexing_queue "
                "ADD COLUMN revision INTEGER NOT NULL DEFAULT 1"
            )
        if "consumer" not in indexing_queue_columns:
            conn.execute(
                "ALTER TABLE indexing_queue "
                "ADD COLUMN consumer TEXT"
            )
        if "claim_expires_at" not in indexing_queue_columns:
            conn.execute(
                "ALTER TABLE indexing_queue "
                "ADD COLUMN claim_expires_at TEXT"
            )
        if "claim_owner_pid" not in indexing_queue_columns:
            conn.execute(
                "ALTER TABLE indexing_queue "
                "ADD COLUMN claim_owner_pid INTEGER"
            )
        # RAG queue rows created before consumer-scoped claims already carry
        # this generation marker. Promote that durable identity during schema
        # reconciliation so an upgrade does not strand pending RAG work.
        conn.execute(
            """
            UPDATE indexing_queue
            SET consumer = 'rag-index'
            WHERE consumer IS NULL
              AND json_valid(payload) = 1
              AND json_type(payload) = 'object'
              AND json_type(payload, '$.rag_enqueue_generation') = 'text'
            """
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS indexing_queue_events (
                event_id TEXT PRIMARY KEY,
                job_id TEXT,
                status TEXT,
                payload TEXT,
                created_at TEXT
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_indexing_queue_events_job_id
            ON indexing_queue_events (job_id)
        """)

    def _support_bundles(self, conn: sqlite3.Connection) -> None:
        """Support bundles and their per-source rows and statuses."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS support_bundles (
                bundle_id TEXT PRIMARY KEY,
                redacted_data TEXT,
                created_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS support_bundle_sources (
                source_row_id TEXT PRIMARY KEY,
                bundle_id TEXT,
                source_index INTEGER,
                source_kind TEXT,
                source_status TEXT,
                source_ref TEXT,
                redacted_data TEXT,
                created_at TEXT
            )
        """)
        support_source_columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(support_bundle_sources)").fetchall()
        }
        if "source_status" not in support_source_columns:
            conn.execute("ALTER TABLE support_bundle_sources ADD COLUMN source_status TEXT")
        rows = conn.execute(
            """
            SELECT source_row_id, redacted_data
            FROM support_bundle_sources
            WHERE source_status IS NULL OR source_status = ''
            """
        ).fetchall()
        for source_row_id, redacted_data in rows:
            try:
                payload = json.loads(redacted_data or "{}")
            except json.JSONDecodeError:
                payload = {}
            source_status = self._hooks.support_source_status(payload)
            if source_status is not None:
                conn.execute(
                    "UPDATE support_bundle_sources SET source_status = ? WHERE source_row_id = ?",
                    (source_status, source_row_id),
                )

    def _audit_provenance(self, conn: sqlite3.Connection) -> None:
        """Audit provenance with its persisted insertion sequence."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_provenance (
                event_id TEXT PRIMARY KEY,
                event_type TEXT,
                timestamp TEXT,
                payload TEXT,
                audit_sequence INTEGER NOT NULL DEFAULT 0
            )
        """)
        audit_columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(audit_provenance)").fetchall()
        }
        if "audit_sequence" not in audit_columns:
            conn.execute(
                "ALTER TABLE audit_provenance "
                "ADD COLUMN audit_sequence INTEGER NOT NULL DEFAULT 0"
            )
        # Capture legacy insertion order into a persisted column once.  History
        # readers must never derive meaning from SQLite's mutable rowid.
        unsequenced_audit_rows = conn.execute(
            "SELECT event_id FROM audit_provenance "
            "WHERE audit_sequence = 0 ORDER BY rowid ASC"
        ).fetchall()
        if unsequenced_audit_rows:
            next_audit_sequence = conn.execute(
                "SELECT COALESCE(MAX(audit_sequence), 0) FROM audit_provenance"
            ).fetchone()[0]
            for (event_id,) in unsequenced_audit_rows:
                next_audit_sequence += 1
                conn.execute(
                    "UPDATE audit_provenance SET audit_sequence = ? "
                    "WHERE event_id = ?",
                    (next_audit_sequence, event_id),
                )

    def _instruction_messages(self, conn: sqlite3.Connection) -> None:
        """Instruction messages and model-request bindings."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS instruction_messages (
                instruction_message_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                message_version TEXT NOT NULL,
                message_hash TEXT NOT NULL,
                display_text TEXT NOT NULL,
                origin TEXT NOT NULL CHECK(origin IN ('notebook', 'app_action')),
                action_id TEXT,
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK(status IN ('active', 'tombstoned')),
                created_at TEXT NOT NULL,
                tombstoned_at TEXT,
                instruction TEXT GENERATED ALWAYS AS (display_text) VIRTUAL,
                instruction_digest TEXT GENERATED ALWAYS AS (
                    CASE
                        WHEN message_hash LIKE 'sha256:%' THEN substr(message_hash, 8)
                        ELSE message_hash
                    END
                ) VIRTUAL
            )
        """)
        instruction_message_columns = {
            row[1]
            for row in conn.execute(
                "PRAGMA table_xinfo(instruction_messages)"
            ).fetchall()
        }
        if "instruction" not in instruction_message_columns:
            conn.execute(
                "ALTER TABLE instruction_messages ADD COLUMN "
                "instruction TEXT GENERATED ALWAYS AS (display_text) VIRTUAL"
            )
        if "instruction_digest" not in instruction_message_columns:
            conn.execute(
                "ALTER TABLE instruction_messages ADD COLUMN instruction_digest TEXT "
                "GENERATED ALWAYS AS (CASE WHEN message_hash LIKE 'sha256:%' "
                "THEN substr(message_hash, 8) ELSE message_hash END) VIRTUAL"
            )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS model_request_instruction_bindings (
                model_request_record_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL,
                action_id TEXT NOT NULL,
                instruction_message_id TEXT NOT NULL,
                instruction_session_id TEXT NOT NULL,
                instruction_message_version TEXT NOT NULL,
                instruction_message_hash TEXT NOT NULL,
                instruction_origin TEXT NOT NULL
                    CHECK(instruction_origin IN ('notebook', 'app_action')),
                created_at TEXT NOT NULL,
                UNIQUE(request_id, action_id, instruction_message_id),
                FOREIGN KEY(instruction_message_id)
                    REFERENCES instruction_messages(instruction_message_id)
            )
        """)

    def _a2ui_reconciliations(self, conn: sqlite3.Connection) -> None:
        """A2UI action reconciliation queue and its legacy event ledger."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS a2ui_action_reconciliations (
                candidate_id TEXT NOT NULL,
                action_id TEXT NOT NULL,
                failure_type TEXT NOT NULL,
                queued_at TEXT NOT NULL,
                PRIMARY KEY (candidate_id, action_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS a2ui_legacy_audit_reconciliation_events (
                event_id TEXT PRIMARY KEY
            )
        """)

    def _schema_migrations(self, conn: sqlite3.Connection) -> None:
        """The applied-migration marker table."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                migration_id TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
        """)

    def _mutation_roots_model_runs_and_proposals(self, conn: sqlite3.Connection) -> None:
        """Legacy mutation roots, notebook compactions, model runs and proposals."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS legacy_mutation_roots (
                event_id TEXT PRIMARY KEY,
                attestation TEXT NOT NULL DEFAULT '',
                migrated_at TEXT NOT NULL
            )
        """)
        legacy_root_cols = {
            col[1]
            for col in conn.execute("PRAGMA table_info(legacy_mutation_roots)").fetchall()
        }
        if "attestation" not in legacy_root_cols:
            conn.execute("ALTER TABLE legacy_mutation_roots ADD COLUMN attestation TEXT NOT NULL DEFAULT ''")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notebook_compactions (
                compaction_id TEXT PRIMARY KEY,
                timestamp TEXT,
                summary TEXT,
                metadata TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS model_runs (
                model_run_id TEXT PRIMARY KEY,
                model_id TEXT NOT NULL,
                instruction_message_id TEXT,
                session_id TEXT,
                instruction_hash TEXT,
                output_hash TEXT,
                output_text TEXT,
                created_at TEXT NOT NULL,
                metadata TEXT,
                FOREIGN KEY(instruction_message_id)
                    REFERENCES instruction_messages(instruction_message_id)
            )
        """)
        mr_cols = {row[1] for row in conn.execute("PRAGMA table_info(model_runs)").fetchall()}
        if "output_hash" not in mr_cols:
            conn.execute("ALTER TABLE model_runs ADD COLUMN output_hash TEXT")
        if "output_text" not in mr_cols:
            conn.execute("ALTER TABLE model_runs ADD COLUMN output_text TEXT")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS proposals (
                proposal_id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL,
                instruction_message_id TEXT,
                model_run_id TEXT,
                base_version_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'accepted', 'rejected', 'superseded')),
                proposal_type TEXT NOT NULL DEFAULT 'patch'
                    CHECK(proposal_type IN ('patch', 'draft', 'rewrite', 'action')),
                diff_text TEXT,
                proposed_content TEXT,
                affected_start_char INTEGER,
                affected_end_char INTEGER,
                decision_actor TEXT,
                decision_reason TEXT,
                resulting_version_id TEXT,
                created_at TEXT NOT NULL,
                decided_at TEXT,
                metadata TEXT,
                FOREIGN KEY(instruction_message_id)
                    REFERENCES instruction_messages(instruction_message_id),
                FOREIGN KEY(model_run_id)
                    REFERENCES model_runs(model_run_id),
                FOREIGN KEY(base_version_id)
                    REFERENCES document_versions(version_id)
            )
        """)
        prop_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(proposals)").fetchall()
        }
        if "base_version_id" not in prop_columns:
            conn.execute("ALTER TABLE proposals ADD COLUMN base_version_id TEXT")

    def _device_identity_and_entitlements(self, conn: sqlite3.Connection) -> None:
        """Device authorizations, device sequences and entitlement snapshots."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS device_authorizations (
                authorization_id TEXT PRIMARY KEY,
                author_principal_id TEXT NOT NULL,
                device_instance_id TEXT NOT NULL,
                public_key_fingerprint TEXT NOT NULL,
                device_public_key TEXT,
                device_name TEXT,
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK(status IN ('active', 'revoked', 'superseded')),
                created_at TEXT NOT NULL,
                revoked_at TEXT,
                revocation_reason TEXT,
                superseded_by_authorization_id TEXT,
                revocation_cutoff_sequence INTEGER,
                revocation_cutoff_hlc TEXT,
                metadata TEXT
            )
        """)
        da_cols = {col[1] for col in conn.execute("PRAGMA table_info(device_authorizations)").fetchall()}
        if "device_public_key" not in da_cols:
            conn.execute("ALTER TABLE device_authorizations ADD COLUMN device_public_key TEXT")
        if "revocation_cutoff_sequence" not in da_cols:
            conn.execute("ALTER TABLE device_authorizations ADD COLUMN revocation_cutoff_sequence INTEGER")
        if "revocation_cutoff_hlc" not in da_cols:
            conn.execute("ALTER TABLE device_authorizations ADD COLUMN revocation_cutoff_hlc TEXT")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_device_authorizations_principal
                ON device_authorizations(author_principal_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_device_authorizations_device
                ON device_authorizations(device_instance_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_device_authorizations_status
                ON device_authorizations(status)
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_device_authorizations_active_device
                ON device_authorizations(device_instance_id) WHERE status = 'active'
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_device_authorizations_active_fingerprint
                ON device_authorizations(public_key_fingerprint) WHERE status = 'active'
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS device_sequences (
                device_instance_id TEXT PRIMARY KEY,
                last_sequence_number INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS entitlement_snapshots (
                snapshot_id TEXT PRIMARY KEY,
                author_principal_id TEXT,
                device_instance_id TEXT,
                entitlements TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'gateway',
                created_at TEXT NOT NULL,
                metadata TEXT
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_entitlement_snapshots_principal
                ON entitlement_snapshots(author_principal_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_entitlement_snapshots_device
                ON entitlement_snapshots(device_instance_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_entitlement_snapshots_created
                ON entitlement_snapshots(created_at)
        """)

    def _pending_mutation_events(self, conn: sqlite3.Connection) -> None:
        """Received mutation events awaiting application."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_mutation_events (
                event_id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                payload TEXT NOT NULL,
                content TEXT,
                received_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_pending_mutation_events_doc
                ON pending_mutation_events(document_id)
        """)
