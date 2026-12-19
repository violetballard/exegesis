"""Per-call audit reads for causal-DAG candidate discovery.

``TrustStoreDB._discover_document_mutation_candidates`` reads one store image
on one connection, and nothing it calls writes.  Within one discovery call the
same audit row is therefore always the same row, and the same payload text
always matches the same pattern.  This module holds the two reads discovery
repeats, made once per call:

- ``AuditRowLookup``: point reads of ``audit_provenance`` by event id.  Each
  id is read at most once per discovery call, including an id with no row.
  The linked-observation check (its existence, event-type and version reads)
  and the parent step of candidate expansion share it.
- ``scan_payloads_naming``: the child step of candidate expansion.  For each
  candidate, in order, it yields the audit rows whose payload text matches
  ``LIKE '%<candidate id>%'``, in table order.  Up to
  ``CHILD_SCAN_BATCH_SIZE`` candidates share one table scan instead of one
  scan each.  SQLite itself evaluates every candidate's ``LIKE``, so the
  textual pre-filter keeps its exact meaning (ASCII case folding, ``%`` and
  ``_`` wildcards, and an id written only through a JSON escape not matching).

Neither is a verdict: discovery applies every admission and rejection rule to
what these return, exactly as before.  Neither caps or skips work: every
candidate is scanned and every id named is read.  A read error propagates to
the caller, which refuses as before.  Neither outlives the discovery call
that made it, and neither may be shared across connections.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from typing import Any

# Candidates whose child scans share one table scan.  It bounds the number of
# bound parameters, the depth of the OR chain and the result columns of one
# statement, and how many rows one statement holds at once; it does not limit
# which candidates are scanned.
CHILD_SCAN_BATCH_SIZE = 100

AuditRow = tuple[Any, Any, Any, Any, Any]
"""``(event_id, event_type, timestamp, payload, audit_sequence)``."""

_ROW_COLUMNS = "event_id, event_type, timestamp, payload, audit_sequence"


class AuditRowLookup:
    """``audit_provenance`` rows by event id, each read at most once per discovery call."""

    __slots__ = ("_conn", "_rows")

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._rows: dict[str, AuditRow | None] = {}

    def get(self, event_id: str) -> AuditRow | None:
        """Return the row whose ``event_id`` equals ``event_id``, or ``None``."""
        if event_id in self._rows:
            return self._rows[event_id]
        row = self._conn.execute(
            f"SELECT {_ROW_COLUMNS} FROM audit_provenance WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        self._rows[event_id] = row
        return row

    def type_and_payload(self, event_id: str) -> tuple[Any, Any] | None:
        """Return ``(event_type, payload)`` for ``event_id``, or ``None``."""
        row = self.get(event_id)
        if row is None:
            return None
        return (row[1], row[3])


def scan_payloads_naming(
    conn: sqlite3.Connection,
    candidate_ids: Sequence[str],
    *,
    batch_size: int | None = None,
) -> Iterator[tuple[str, list[AuditRow]]]:
    """Yield ``(candidate_id, rows)`` for each candidate, in the order given.

    ``rows`` are the ``audit_provenance`` rows whose ``payload LIKE
    '%<candidate_id>%'``, in rowid (table) order: the rows, and the order, a
    ``SELECT ... WHERE payload LIKE ?`` scan for that candidate alone returns.
    Rows are shared between candidates, not copied.  ``batch_size`` defaults
    to ``CHILD_SCAN_BATCH_SIZE``, read at call time.
    """
    size = CHILD_SCAN_BATCH_SIZE if batch_size is None else batch_size
    if size < 1:
        raise ValueError("batch_size must be at least 1")
    ids = list(candidate_ids)
    for start in range(0, len(ids), size):
        batch = ids[start:start + size]
        matches = [f"payload LIKE ?{index}" for index in range(1, len(batch) + 1)]
        sql = (
            f"SELECT {_ROW_COLUMNS}, {', '.join(matches)} "
            f"FROM audit_provenance WHERE {' OR '.join(matches)} ORDER BY rowid"
        )
        fetched = conn.execute(sql, tuple(f"%{cand_id}%" for cand_id in batch)).fetchall()
        per_candidate: list[list[AuditRow]] = [[] for _ in batch]
        for record in fetched:
            row: AuditRow = record[:5]
            for position, matched in enumerate(record[5:]):
                if matched:
                    per_candidate[position].append(row)
        yield from zip(batch, per_candidate)
