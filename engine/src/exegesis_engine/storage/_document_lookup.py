"""Typed document identity, label and lifecycle queries for one store transaction.

``ProjectStore`` decides policy (which name a caller means, when a write is
refused, which name is taken). The SQL and the private ``TrustStoreDB``
resolution helpers those decisions read live here, behind methods whose names
say which kind of identity they answer:

* *current label* methods resolve a name the way a reader means it today: a
  live label wins over an older immutable ID that happens to equal it;
* *exact identity* methods prefer an immutable document ID in any deletion
  state, then fall back to the current label;
* methods taking a ``document_id`` read that one row and resolve nothing.

Every method runs on the connection the lookup was opened with, so a group of
checks made through one lookup reads one authenticated snapshot, and a lookup
opened for writing joins the caller's write transaction.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator


class DocumentSelectionError(ValueError):
    """A safe refusal to resolve a document selector."""


@dataclass(frozen=True)
class DocumentSelector:
    value: str
    exact_id: bool

    def __post_init__(self) -> None:
        if type(self.value) is not str or not self.value.strip() or "\x00" in self.value:
            raise DocumentSelectionError("A non-empty document selector is required.")
        if type(self.exact_id) is not bool:
            raise TypeError("exact_id must be a boolean")


class DocumentLookup:
    """Queries over one open encrypted-store connection."""

    __slots__ = ("_db", "conn")

    def __init__(self, db: Any, conn: Any) -> None:
        self._db = db
        self.conn = conn

    # Identity resolution -------------------------------------------------

    def current_document_id(self, name: str) -> str:
        """Resolve ``name`` with current-label intent."""
        return self._db._resolve_document_id(self.conn, name)

    def exact_document_id_first(self, name: str) -> str:
        """Resolve ``name`` with exact-identity intent, then as a label."""
        return self._db._resolve_document_id_with_exact_precedence(self.conn, name)

    def label_renamed_away(self, document_id: str, label: str) -> bool:
        """Return True when ``label`` is a former label of ``document_id``."""
        return self._db._label_was_renamed_away(self.conn, document_id, label)

    # One row, addressed by immutable ID ----------------------------------

    def active_label(self, document_id: str) -> str | None:
        """Return the stored label of an active row, or None when not active."""
        row = self.conn.execute(
            "SELECT label FROM documents WHERE document_id = ? AND deletion_state = 'active'",
            (document_id,),
        ).fetchone()
        return row[0] if row else None

    def resolve_active_selection(self, selector: DocumentSelector) -> tuple[str, str]:
        """Return the exact ID and current label of an eligible action target."""
        document_id = selector.value if selector.exact_id else self.current_document_id(selector.value)
        row = self.conn.execute(
            "SELECT label FROM documents WHERE document_id = ? AND deletion_state = 'active' "
            "AND COALESCE(item_type, 'document') = 'document'",
            (document_id,),
        ).fetchone()
        if row is not None:
            label = row[0] or document_id
            if (
                (selector.exact_id or label == selector.value)
                and self.current_document_id(label) == document_id
            ):
                return document_id, label
        raise DocumentSelectionError("No active document matches the selector.")

    def resolve_trash_selection(self, selector: DocumentSelector) -> str:
        """Resolve exactly one eligible trash row without reading its content."""
        if selector.exact_id:
            column = "document_id"
        else:
            if self.name_in_active_use(selector.value):
                raise DocumentSelectionError("This label is active. Use the immutable ID of the trash item.")
            column = "label"

        rows = self.conn.execute(
            f"SELECT document_id FROM documents WHERE {column} = ? AND deletion_state = 'trashed' "
            "AND COALESCE(item_type, 'document') = 'document' LIMIT 2",
            (selector.value,),
        ).fetchall()
        if len(rows) > 1:
            raise DocumentSelectionError("More than one trash item has this label. Use its immutable ID.")
        if not rows:
            raise DocumentSelectionError("No eligible trash document matches the selector.")
        return rows[0][0]

    def resolve_history_selection(self, selector: DocumentSelector) -> str:
        """Resolve a current label or a forensic immutable ID for a history read."""
        if not selector.exact_id:
            if self.name_in_active_use(selector.value):
                return self.resolve_active_selection(selector)[0]
            return self.resolve_trash_selection(selector)
        row = self.conn.execute(
            "SELECT document_id FROM documents WHERE document_id = ? "
            "AND COALESCE(item_type, 'document') = 'document'",
            (selector.value,),
        ).fetchone()
        if row is None:
            raise DocumentSelectionError("No document matches the selector.")
        return row[0]

    def deletion_state(self, document_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT deletion_state FROM documents WHERE document_id = ?",
            (document_id,),
        ).fetchone()
        return row[0] if row else None

    def label_and_deletion_state(self, document_id: str) -> tuple[str | None, str | None] | None:
        row = self.conn.execute(
            "SELECT label, deletion_state FROM documents WHERE document_id = ?",
            (document_id,),
        ).fetchone()
        return (row[0], row[1]) if row else None

    # Names and collisions ------------------------------------------------

    def newest_other_holder_state(self, label: str, excluding_document_id: str) -> str | None:
        """Lifecycle of the newest active or trashed row, other than the given one, holding ``label``."""
        row = self.conn.execute(
            "SELECT deletion_state FROM documents WHERE label = ? AND document_id != ? AND deletion_state IN ('active', 'trashed') ORDER BY updated_at DESC, document_id DESC LIMIT 1",
            (label, excluding_document_id),
        ).fetchone()
        return row[0] if row else None

    def name_in_active_use(self, name: str) -> bool:
        """Return True when a live label (or an unlabelled live ID) equals ``name``.

        A historic stable ID can resolve after a rename without occupying its
        former display path, so collisions compare live labels only.
        """
        return self.conn.execute(
            "SELECT 1 FROM documents WHERE deletion_state = 'active' AND is_deleted = 0 AND (label = ? OR (label = '' AND document_id = ?)) LIMIT 1",
            (name, name),
        ).fetchone() is not None

    def active_holders_of_name(self, name: str, excluding_document_id: str) -> list[tuple[str, str]]:
        """Active rows, other than the given one, whose label or ID equals ``name``."""
        return [
            (row[0], row[1])
            for row in self.conn.execute(
                "SELECT document_id, label FROM documents WHERE document_id != ? AND deletion_state = 'active' "
                "AND (label = ? OR (label = '' AND document_id = ?) OR document_id = ?)",
                (excluding_document_id, name, name, name),
            ).fetchall()
        ]

    def active_item_type_for_label(self, label: str) -> str | None:
        """Return the item type of the active row labelled ``label``, or None when there is none."""
        row = self.conn.execute(
            "SELECT item_type FROM documents WHERE label = ? AND deletion_state = 'active'",
            (label,),
        ).fetchone()
        if row is None:
            return None
        return row[0] or "document"

    def any_row_named(self, name: str) -> bool:
        """Return True when any row, in any lifecycle state, has ``name`` as ID or label."""
        return self.conn.execute(
            "SELECT 1 FROM documents WHERE document_id = ? OR label = ?",
            (name, name),
        ).fetchone() is not None

    # Lifecycle listings --------------------------------------------------

    def trashed_rows(self) -> list[dict[str, Any]]:
        return [
            dict(zip(("internal_id", "original_id", "content", "trashed_at", "item_type"), row))
            for row in self.conn.execute(
                "SELECT document_id, label, content, updated_at, item_type FROM documents WHERE deletion_state = 'trashed' ORDER BY updated_at, document_id"
            )
        ]

    # Write planning ------------------------------------------------------

    def operation_recorded(self, operation_id: str) -> bool:
        """Return True when a write with this operation ID was already applied."""
        return bool(self._db._find_prior_operation(self.conn, operation_id))

    def resolve_write_target(self, document_id: str, *, label: str, metadata: dict[str, Any]) -> tuple[str, str, int]:
        """Return the target immutable ID, the effective label and the reuse flag for a write."""
        return self._db._resolve_write_target(self.conn, document_id, label=label, metadata=metadata)

    # Device authorization ------------------------------------------------

    def any_device_authorization(self) -> bool:
        return self.conn.execute("SELECT 1 FROM device_authorizations LIMIT 1").fetchone() is not None

    def authorize_local_installation(self) -> None:
        principal_id, fingerprint, signing_key = self._db._get_device_identity()
        self._db._authorize_device_conn(
            self.conn,
            author_principal_id=principal_id,
            public_key_fingerprint=fingerprint,
            signing_key=signing_key,
            label="Local Installation",
        )


@contextmanager
def open_document_lookup(db: Any, *, write: bool = False) -> Iterator[DocumentLookup]:
    """Open one store transaction and yield queries bound to it.

    ``write=True`` opens (or joins) a write transaction; otherwise a read-only
    connection is used where the store offers one.
    """
    connect = db._connect if write else getattr(db, "_connect_readonly", db._connect)
    with connect() as conn:
        yield DocumentLookup(db, conn)


__all__ = ["DocumentLookup", "open_document_lookup"]
