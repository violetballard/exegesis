"""Read promotion candidate provenance against durable project evidence."""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from exegesis_engine.audit.redaction import json_sha256
from exegesis_engine.storage._diagnostic_image import (
    _read_only_db_conn,
    _validate_diagnostic_db_path,
)
from exegesis_engine.storage.diagnostic_artifacts import ProjectAuditArtifacts, ProjectStoreArtifacts
from exegesis_engine.storage.diagnostic_metrics import _count_a2ui_candidates

PROVENANCE_AUDIT_SCAN_MAX_BYTES = 1_000_000

PROVENANCE_KIND_EVENT = "event"
PROVENANCE_KIND_WORKFLOW = "workflow"
PROVENANCE_KIND_MODEL = "model"
PROVENANCE_KIND_CONTEXT = "context"
PROVENANCE_KIND_DOCUMENT = "document"
PROVENANCE_KIND_CAPTURE = "capture"
PROVENANCE_KIND_ACTION = "action"

SOURCE_PROVENANCE_KINDS: set[str] = {
    PROVENANCE_KIND_EVENT,
    PROVENANCE_KIND_WORKFLOW,
    PROVENANCE_KIND_MODEL,
    PROVENANCE_KIND_CONTEXT,
    PROVENANCE_KIND_DOCUMENT,
}

_KEY_TO_PROVENANCE_KIND: dict[str, str] = {
    "event_id": PROVENANCE_KIND_EVENT,
    "audit_event_id": PROVENANCE_KIND_EVENT,
    "event_ref": PROVENANCE_KIND_EVENT,
    "source_event_id": PROVENANCE_KIND_EVENT,
    "workflow_id": PROVENANCE_KIND_WORKFLOW,
    "workflow_run_id": PROVENANCE_KIND_WORKFLOW,
    "engine_run_id": PROVENANCE_KIND_WORKFLOW,
    "run_id": PROVENANCE_KIND_WORKFLOW,
    "source_run_id": PROVENANCE_KIND_WORKFLOW,
    "execution_id": PROVENANCE_KIND_WORKFLOW,
    "workflow_card_id": PROVENANCE_KIND_CAPTURE,
    "card_id": PROVENANCE_KIND_CAPTURE,
    "candidate_id": PROVENANCE_KIND_CAPTURE,
    "candidate_ref_sha256": PROVENANCE_KIND_CAPTURE,
    "workflow_card_type_ref_sha256": PROVENANCE_KIND_CAPTURE,
    "card_schema_ref_sha256": PROVENANCE_KIND_CAPTURE,
    "model_run_id": PROVENANCE_KIND_MODEL,
    "model_run_ref": PROVENANCE_KIND_MODEL,
    "producing_model_id": PROVENANCE_KIND_MODEL,
    "producing_model": PROVENANCE_KIND_MODEL,
    "model_id": PROVENANCE_KIND_MODEL,
    "request_id": PROVENANCE_KIND_MODEL,
    "session_id": PROVENANCE_KIND_MODEL,
    "trace_id": PROVENANCE_KIND_MODEL,
    "context_ref": PROVENANCE_KIND_CONTEXT,
    "context_fingerprint": PROVENANCE_KIND_CONTEXT,
    "basket_item_refs": PROVENANCE_KIND_CONTEXT,
    "basket_item_ids": PROVENANCE_KIND_CONTEXT,
    "basket_item_id": PROVENANCE_KIND_CONTEXT,
    "source_basket_item_ids": PROVENANCE_KIND_CONTEXT,
    "document_id": PROVENANCE_KIND_DOCUMENT,
    "document_ref": PROVENANCE_KIND_DOCUMENT,
    "document_version_id": PROVENANCE_KIND_DOCUMENT,
    "version_id": PROVENANCE_KIND_DOCUMENT,
    "version_ref": PROVENANCE_KIND_DOCUMENT,
    "patch_id": PROVENANCE_KIND_DOCUMENT,
    "patch_ref": PROVENANCE_KIND_DOCUMENT,
    "intended_target": PROVENANCE_KIND_DOCUMENT,
    "target_document_id": PROVENANCE_KIND_DOCUMENT,
}

_CANONICAL_PROVENANCE_REF_KEYS: tuple[str, ...] = tuple(_KEY_TO_PROVENANCE_KIND.keys())

_GENERIC_NON_REFERENCE_VALUES: set[str] = {
    "success",
    "ok",
    "error",
    "failed",
    "failure",
    "pending",
    "completed",
    "draft",
    "under_review",
    "promoted",
    "rejected",
    "true",
    "false",
    "none",
    "null",
    "undefined",
    "0",
    "1",
    "-1",
    "0.0",
    "1.0",
    "-1.0",
    "0.00",
    "1.00",
    "nan",
    "inf",
    "-inf",
    "infinity",
    "-infinity",
    "200",
    "400",
    "404",
    "500",
}


def is_valid_ref_value(val: object) -> bool:
    if isinstance(val, bool) or not isinstance(val, (str, int, float)):
        return False
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return False
        if val in (0.0, 1.0, -1.0) or (val.is_integer() and int(val) in (0, 1, -1)):
            return False
    s = str(val).strip()
    if not s or s.lower() in _GENERIC_NON_REFERENCE_VALUES:
        return False
    if isinstance(val, (int, float)):
        try:
            fval = float(val)
            if fval in (0.0, 1.0, -1.0) or (fval.is_integer() and str(int(fval)) in _GENERIC_NON_REFERENCE_VALUES):
                return False
        except (ValueError, OverflowError):
            pass
    return True


def is_provenance_ref_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    key_lower = key.strip().lower()
    return (
        key_lower in _KEY_TO_PROVENANCE_KIND
        or key_lower.endswith(("_id", "_ref", "_fingerprint", "_sha256", "_refs", "_ids"))
    )


def extract_candidate_provenance_references(prov_data: object) -> tuple[bool, set[tuple[str, str]]]:
    """Inspect candidate provenance structure and extract typed reference tuples (kind, value).

    Returns (is_structurally_valid, extracted_references).
    Rejects linkless structures such as empty dicts, {"note": true}, {"safe_references": {}},
    unknown safe_references keys, or candidates lacking candidate-specific source provenance.
    """
    if not isinstance(prov_data, dict) or not prov_data:
        return False, set()

    extracted_refs: set[tuple[str, str]] = set()

    # 1. safe_references dict
    if "safe_references" in prov_data:
        safe_refs = prov_data["safe_references"]
        if not isinstance(safe_refs, dict):
            return False, set()
        for k, v in safe_refs.items():
            if not isinstance(k, str):
                return False, set()
            kind = _KEY_TO_PROVENANCE_KIND.get(k.strip().lower())
            if kind is None:
                return False, set()
            if is_valid_ref_value(v):
                extracted_refs.add((kind, str(v).strip()))
            elif isinstance(v, (list, tuple, set)):
                if len(v) == 0:
                    continue
                for elem in v:
                    if is_valid_ref_value(elem):
                        extracted_refs.add((kind, str(elem).strip()))
                    else:
                        return False, set()
            else:
                return False, set()

    # 2. normalized_action_refs list
    action_refs = prov_data.get("normalized_action_refs")
    if isinstance(action_refs, list):
        for action in action_refs:
            if isinstance(action, dict):
                act_id = action.get("action_id") or action.get("id")
                payload_fp = action.get("payload_fingerprint")
                if is_valid_ref_value(act_id):
                    extracted_refs.add((PROVENANCE_KIND_ACTION, str(act_id).strip()))
                if is_valid_ref_value(payload_fp):
                    extracted_refs.add((PROVENANCE_KIND_ACTION, str(payload_fp).strip()))

    # 3. Direct reference keys
    for key in _CANONICAL_PROVENANCE_REF_KEYS:
        if key in prov_data:
            kind = _KEY_TO_PROVENANCE_KIND.get(key)
            if kind is not None:
                val = prov_data[key]
                if is_valid_ref_value(val):
                    extracted_refs.add((kind, str(val).strip()))
                elif isinstance(val, (list, tuple, set)):
                    for elem in val:
                        if is_valid_ref_value(elem):
                            extracted_refs.add((kind, str(elem).strip()))

    if not extracted_refs:
        return False, set()

    # Require a candidate-specific source provenance link (event, workflow, model,
    # context or document). Capture and action references name the candidate, its
    # card or its actions; they are not source provenance and never satisfy this
    # requirement on their own.
    has_source_prov = any(kind in SOURCE_PROVENANCE_KINDS for kind, _val in extracted_refs)
    if not has_source_prov:
        return False, set()

    return True, extracted_refs


def determine_column_kind(col: str, tbl: str) -> str | None:
    col_lower = col.lower()
    if col_lower in _KEY_TO_PROVENANCE_KIND:
        return _KEY_TO_PROVENANCE_KIND[col_lower]
    if col_lower in ("id", "ref", "version_id", "version_ref"):
        if tbl in ("documents", "document_blocks", "document_versions"):
            return PROVENANCE_KIND_DOCUMENT
        elif tbl == "engine_runs":
            return PROVENANCE_KIND_WORKFLOW
        elif tbl == "model_runs":
            return PROVENANCE_KIND_MODEL
        elif tbl in ("baskets", "basket_items", "basket_lifecycle", "basket_lifecycle_events"):
            return PROVENANCE_KIND_CONTEXT
    return None


# Durable tables whose identifier columns name provenance targets (see determine_column_kind).
_DURABLE_ENTITY_TABLES: tuple[str, ...] = (
    "documents",
    "document_blocks",
    "document_versions",
    "engine_runs",
    "model_runs",
    "baskets",
    "basket_items",
    "basket_lifecycle",
    "basket_lifecycle_events",
)
# Audit tables and the JSON column that carries each event's redacted payload.
_AUDIT_PAYLOAD_SOURCES: tuple[tuple[str, str], ...] = (
    ("audit_provenance", "payload"),
    ("audit_events", "metadata"),
)
# Keys under which a redacted reference keeps its value or fingerprint.
_FINGERPRINT_VALUE_KEYS: tuple[str, ...] = ("value_fingerprint", "fingerprint", "raw_value", "id", "value", "ref")
_NAMED_CONTAINER_KEYS = frozenset({
    "saved_document",
    "imported_document",
    "safe_references",
    "provenance",
    "output_provenance",
    "data",
    "payload",
    "result",
    "response",
    "metadata",
    "request",
    "context",
    "context_assembly",
    "context_references",
    "output",
    "session",
    "sessions",
    "preview",
    "card_dict",
    "decision_record",
})
_CONTAINER_KEY_SUFFIXES: tuple[str, ...] = (
    "_data",
    "_payload",
    "_result",
    "_response",
    "_metadata",
    "_request",
    "_provenance",
)
_MAX_PAYLOAD_SCAN_DEPTH = 8
_SCAN_FETCH_ROWS = 1000


def _is_scalar_ref(value: object) -> bool:
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _is_container_key(key_lower: str) -> bool:
    return key_lower in _NAMED_CONTAINER_KEYS or key_lower.endswith(_CONTAINER_KEY_SUFFIXES)


def _audit_fingerprint_aliases(candidate_refs: set[tuple[str, str]] | None) -> dict[tuple[str, str], str]:
    # Audit redaction fingerprints the JSON value with ensure_ascii=False,
    # whereas generated surface references use a different identity hash.
    # Resolve legacy candidate IDs only when the same typed fingerprint is
    # actually present in durable data, supporting both canonical non-escaped
    # fingerprints and historical ASCII-escaped fingerprints for compatibility.
    aliases: dict[tuple[str, str], str] = {}
    for kind, ref in (candidate_refs or set()):
        if not is_valid_ref_value(ref):
            continue
        for ensure_ascii in (False, True):
            fingerprint = json_sha256(ref, errors="strict", ensure_ascii=ensure_ascii)
            aliases[(kind, fingerprint)] = ref
    return aliases


def collect_durable_provenance_targets(
    candidate_conn: sqlite3.Connection,
    trust_db_path: Path | None = None,
    candidate_refs: set[tuple[str, str]] | None = None,
    truncation_unmet: list[str] | None = None,
    *,
    open_read_only_db: Callable[[Path], AbstractContextManager[sqlite3.Connection]] | None = None,
    only_candidate_refs: bool = False,
) -> set[tuple[str, str]]:
    """Collect known durable event IDs, payload references, and entity IDs as typed tuples (kind, value) from database.

    Scans the durable tables of candidate_conn completely, 1000 rows at a time.
    The trust database at trust_db_path is scanned only when it is no larger
    than PROVENANCE_AUDIT_SCAN_MAX_BYTES.  A scan that fails, a failed
    candidate-reference lookup, an unsafe trust-database path or a trust
    database skipped for its size is reported in ``truncation_unmet`` (by
    exception type only, never by content), so a caller can tell an
    incomplete scan from missing provenance.

    ``trust_db_path`` names an encrypted trust store to scan as well; it is
    opened only through ``open_read_only_db``, which the caller must supply
    with it.

    By default every durable target found is returned, so memory grows with the
    size of the scanned stores.  With ``only_candidate_refs=True`` the scan is
    the same but only targets that are members of ``candidate_refs`` are kept,
    so memory is bounded by the candidate references rather than by the stores;
    the result is then exactly the candidate references with a durable target.
    """
    if trust_db_path is not None and open_read_only_db is None:
        raise TypeError("open_read_only_db is required when trust_db_path is given")
    from exegesis_engine.services.a2ui_surface_lifecycle import identity_reference_fingerprint

    targets: set[tuple[str, str]] = set()
    audit_aliases = _audit_fingerprint_aliases(candidate_refs)
    retained_refs: frozenset[tuple[str, str]] | None = (
        frozenset(candidate_refs or ()) if only_candidate_refs else None
    )

    def _report(message: str) -> None:
        if truncation_unmet is not None:
            truncation_unmet.append(message)

    def _keep(target: tuple[str, str]) -> None:
        if retained_refs is None or target in retained_refs:
            targets.add(target)

    def _add_target(kind: str, val: object) -> None:
        if not is_valid_ref_value(val):
            return
        val_str = str(val).strip()
        _keep((kind, val_str))
        original_ref = audit_aliases.get((kind, val_str))
        if original_ref is not None:
            _keep((kind, original_ref))
        fp = identity_reference_fingerprint(val if isinstance(val, (int, float)) else val_str)
        if fp and fp.lower() not in _GENERIC_NON_REFERENCE_VALUES:
            _keep((kind, fp))

    def _add_reference(kind: str, value: object, depth: int) -> None:
        if _is_scalar_ref(value):
            _add_target(kind, value)
        elif isinstance(value, dict):
            for fp_key in _FINGERPRINT_VALUE_KEYS:
                if fp_key in value and _is_scalar_ref(value[fp_key]):
                    _add_target(kind, value[fp_key])
            _scan_payload_dict(value, depth + 1)

    def _scan_payload_dict(pdict: dict[str, Any], depth: int = 0) -> None:
        if depth > _MAX_PAYLOAD_SCAN_DEPTH:
            _report(f"Payload dictionary recursion exceeded maximum depth ({_MAX_PAYLOAD_SCAN_DEPTH})")
            return
        for k, v in pdict.items():
            k_lower = k.lower() if isinstance(k, str) else ""
            kind = _KEY_TO_PROVENANCE_KIND.get(k_lower)
            if kind is not None:
                if isinstance(v, (list, tuple, set)):
                    for item in v:
                        _add_reference(kind, item, depth)
                else:
                    _add_reference(kind, v, depth)
            elif _is_container_key(k_lower):
                if isinstance(v, dict):
                    _scan_payload_dict(v, depth + 1)
                elif isinstance(v, (list, tuple, set)):
                    for item in v:
                        if isinstance(item, dict):
                            _scan_payload_dict(item, depth + 1)

    def _table_columns(cursor: sqlite3.Cursor, tbl: str) -> list[str]:
        cursor.execute(f"PRAGMA table_info({tbl})")
        return [r[1] for r in cursor.fetchall()]

    def _lookup_exact_candidate_ref(
        cursor: sqlite3.Cursor,
        tables: set[str],
        ref_kind: str,
        ref_val: str,
    ) -> None:
        fp = identity_reference_fingerprint(ref_val)
        probes = (ref_val,) if not fp or fp == ref_val else (ref_val, fp)
        for tbl in _DURABLE_ENTITY_TABLES:
            if tbl not in tables:
                continue
            for c in _table_columns(cursor, tbl):
                if determine_column_kind(c, tbl) != ref_kind:
                    continue
                for probe in probes:
                    cursor.execute(f"SELECT {c} FROM {tbl} WHERE {c} = ? LIMIT 1", (probe,))
                    if cursor.fetchone() is not None:
                        _add_target(ref_kind, ref_val)
                        return

    def _scan_audit_payloads(cursor: sqlite3.Cursor, tbl: str, column: str) -> None:
        cursor.execute(f"SELECT event_id, {column} FROM {tbl}")
        while rows := cursor.fetchmany(_SCAN_FETCH_ROWS):
            for event_id, payload_raw in rows:
                _add_target(PROVENANCE_KIND_EVENT, event_id)
                if not payload_raw:
                    continue
                try:
                    pdata = json.loads(payload_raw) if isinstance(payload_raw, str) else payload_raw
                except ValueError:
                    # A payload that is not JSON carries no references to collect.
                    continue
                if isinstance(pdata, dict):
                    _scan_payload_dict(pdata)

    def _scan_entity_table(cursor: sqlite3.Cursor, tbl: str) -> None:
        col_specs = [
            (c, k) for c in _table_columns(cursor, tbl) if (k := determine_column_kind(c, tbl)) is not None
        ]
        if not col_specs:
            return
        cursor.execute(f"SELECT {', '.join(c for c, _k in col_specs)} FROM {tbl}")
        while rows := cursor.fetchmany(_SCAN_FETCH_ROWS):
            for row in rows:
                for (_c, k), val in zip(col_specs, row):
                    _add_target(k, val)

    def _scan_conn(conn: sqlite3.Connection, label: str) -> None:
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {row[0] for row in cursor.fetchall()}
            for tbl, column in _AUDIT_PAYLOAD_SOURCES:
                if tbl in tables:
                    _scan_audit_payloads(cursor, tbl, column)
            for tbl in _DURABLE_ENTITY_TABLES:
                if tbl in tables:
                    _scan_entity_table(cursor, tbl)
        except Exception as exc:
            _report(f"Durable provenance scan of the {label} failed ({type(exc).__name__})")
            return
        lookup_failure: str | None = None
        for ref_kind, ref_val in candidate_refs or ():
            if (ref_kind, ref_val) in targets:
                continue
            try:
                _lookup_exact_candidate_ref(cursor, tables, ref_kind, ref_val)
            except Exception as exc:
                lookup_failure = lookup_failure or type(exc).__name__
        if lookup_failure is not None:
            _report(f"Durable provenance lookup in the {label} failed ({lookup_failure})")

    _scan_conn(candidate_conn, "candidate store")
    if trust_db_path and trust_db_path.exists() and trust_db_path != Path(":memory:"):
        try:
            _validate_diagnostic_db_path(trust_db_path)
            if trust_db_path.stat().st_size > PROVENANCE_AUDIT_SCAN_MAX_BYTES:
                _report("Durable provenance scan skipped the trust database: it exceeds the command scan limit")
            else:
                with open_read_only_db(trust_db_path) as trust_conn:
                    _scan_conn(trust_conn, "trust database")
        except Exception as exc:
            _report(f"Durable provenance scan of the trust database failed ({type(exc).__name__})")

    return targets


def collect_candidate_provenance_references(
    raw_provenance_values: Iterable[object],
) -> tuple[list[tuple[bool, set[tuple[str, str]]]], set[tuple[str, str]]]:
    """Parse stored candidate provenance values into typed references.

    Returns one ``(is_valid, refs)`` entry per value, in order, and the union
    of the references of every valid entry.  An empty, non-JSON or otherwise
    unparseable value yields ``(False, set())``.
    """
    candidate_references: list[tuple[bool, set[tuple[str, str]]]] = []
    all_refs: set[tuple[str, str]] = set()
    for prov_raw in raw_provenance_values:
        if not prov_raw:
            candidate_references.append((False, set()))
            continue
        try:
            prov_data = json.loads(prov_raw) if isinstance(prov_raw, str) else prov_raw
            is_valid, refs = extract_candidate_provenance_references(prov_data)
        except Exception:
            candidate_references.append((False, set()))
            continue
        candidate_references.append((is_valid, refs))
        if is_valid:
            all_refs.update(refs)
    return candidate_references, all_refs


def collect_auxiliary_audit_provenance_targets(
    audit_db_paths: Iterable[Path],
    *,
    seen_paths: set[Path | None],
    candidate_refs: set[tuple[str, str]],
    unmet: list[str],
    open_read_only_db: Callable[[Path], AbstractContextManager[sqlite3.Connection]],
    only_candidate_refs: bool = False,
    include_error_details: bool = True,
) -> set[tuple[str, str]]:
    """Collect durable targets from auxiliary audit databases.

    Each existing path not already in ``seen_paths`` is added to it, checked
    for symlinks and the scan limit, and scanned through
    ``open_read_only_db``.  An oversized database, an unsafe path, or a scan
    truncation is recorded in ``unmet``; other failures to read a database
    are skipped.  ``only_candidate_refs`` is passed on to
    collect_durable_provenance_targets for each scan.
    """
    targets: set[tuple[str, str]] = set()
    for t_path in audit_db_paths:
        if not (t_path and (t_path.exists() or t_path.is_symlink()) and t_path not in seen_paths):
            continue
        seen_paths.add(t_path)
        try:
            _validate_diagnostic_db_path(t_path)
            if t_path.stat().st_size > PROVENANCE_AUDIT_SCAN_MAX_BYTES:
                unmet.append(
                    f"Auxiliary audit database '{t_path.name}' exceeds command scan limit ({t_path.stat().st_size} bytes)"
                )
            else:
                with open_read_only_db(t_path) as trust_conn:
                    targets.update(
                        collect_durable_provenance_targets(
                            trust_conn,
                            candidate_refs=candidate_refs,
                            truncation_unmet=unmet,
                            only_candidate_refs=only_candidate_refs,
                        )
                    )
        except Exception as exc:
            detail = str(exc)
            if "exceeds command scan limit" in detail or "is not safe" in detail:
                unmet.append(detail if include_error_details else "Auxiliary audit database inspection error")
    return targets


def count_provenance_linked_candidates(
    candidate_references: Iterable[tuple[bool, set[tuple[str, str]]]],
    durable_targets: set[tuple[str, str]],
) -> int:
    """Count valid candidates with at least one source reference among ``durable_targets``."""
    return sum(
        1
        for is_valid, refs in candidate_references
        if is_valid
        and any(
            (kind, ref) in durable_targets
            for kind, ref in refs
            if kind in SOURCE_PROVENANCE_KINDS
        )
    )


def _select_promotion_trust_db(
    artifacts: ProjectStoreArtifacts,
    candidate_store_path: Path,
    unmet: list[str],
    *,
    include_error_details: bool,
) -> tuple[Path | None, Path | None]:
    """Return ``(trust database found, trust database to scan)`` for closeout.

    The canonical store is preferred over a legacy one.  It is scanned only
    when it is a different, safe file within the scan limit; an oversized or
    unsafe trust database is recorded in ``unmet``.
    """
    if artifacts.canonical_db.exists():
        trust_db_candidate: Path | None = artifacts.canonical_db
    elif artifacts.legacy_db.exists():
        trust_db_candidate = artifacts.legacy_db
    else:
        trust_db_candidate = None
    trust_db_to_scan = None
    if (
        trust_db_candidate
        and trust_db_candidate.exists()
        and trust_db_candidate != candidate_store_path
        and trust_db_candidate != Path(":memory:")
    ):
        try:
            _validate_diagnostic_db_path(trust_db_candidate)
            if trust_db_candidate.stat().st_size > PROVENANCE_AUDIT_SCAN_MAX_BYTES:
                unmet.append(
                    f"SQLite trust database exceeds command scan limit ({trust_db_candidate.stat().st_size} bytes)"
                )
            else:
                trust_db_to_scan = trust_db_candidate
        except Exception as exc:
            message = "SQLite trust database inspection error"
            unmet.append(f"{message}: {exc}" if include_error_details else message)
    return trust_db_candidate, trust_db_to_scan


@dataclass(frozen=True)
class PromotionProvenanceEvidence:
    candidate_count: int
    provenance_linked_candidate_count: int
    unmet_requirements: tuple[str, ...]


def read_promotion_provenance(
    artifacts: ProjectStoreArtifacts,
    candidate_store_path: Path,
    *,
    include_parent_audit: bool,
    include_error_details: bool,
) -> PromotionProvenanceEvidence:
    """Project candidate counts and blockers from one selected candidate image."""
    project_root = artifacts.canonical_db.parent
    unmet: list[str] = []
    candidate_count = 0
    linked_candidate_count = 0
    try:
        with _read_only_db_conn(candidate_store_path) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            candidate_count = _count_a2ui_candidates(conn)
            if candidate_count > 0:
                trust_db_candidate, trust_db_to_scan = _select_promotion_trust_db(
                    artifacts, candidate_store_path, unmet, include_error_details=include_error_details,
                )
                candidates, candidate_refs = collect_candidate_provenance_references(
                    row[0] for row in conn.execute("SELECT provenance FROM a2ui_candidates")
                )
                targets = collect_durable_provenance_targets(
                    conn,
                    trust_db_path=trust_db_to_scan,
                    candidate_refs=candidate_refs,
                    truncation_unmet=unmet,
                    open_read_only_db=_read_only_db_conn,
                    only_candidate_refs=True,
                )
                targets.update(
                    collect_auxiliary_audit_provenance_targets(
                        ProjectAuditArtifacts.at(project_root).auxiliary_db_paths(
                            project_root.parent if include_parent_audit else None, candidate_store_path,
                        ),
                        seen_paths={candidate_store_path, trust_db_candidate},
                        candidate_refs=candidate_refs,
                        unmet=unmet,
                        open_read_only_db=_read_only_db_conn,
                        only_candidate_refs=True,
                        include_error_details=include_error_details,
                    )
                )
                linked_candidate_count = count_provenance_linked_candidates(candidates, targets)

            if candidate_count == 0:
                unmet.append("A2UI candidate store contains no promotion candidates")
            elif linked_candidate_count == 0:
                unmet.append("A2UI candidate store contains no promotion candidates with valid provenance links")
            elif linked_candidate_count < candidate_count:
                unmet.append("A2UI candidate store contains candidates lacking required provenance links")
    except Exception as exc:
        message = "A2UI candidate store inspection error"
        unmet.append(f"{message}: {exc}" if include_error_details else message)

    return PromotionProvenanceEvidence(candidate_count, linked_candidate_count, tuple(unmet))
