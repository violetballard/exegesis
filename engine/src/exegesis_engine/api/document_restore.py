"""Publish Trash restores against the authenticated project opening."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from exegesis_shared.utils.document_names import document_label

from exegesis_engine.storage.project_store import ProjectStore

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from exegesis_engine.api.mutation_checkpoint import _RestoreAsDocumentCheckpoint, _RestoreDocumentCheckpoint
    from exegesis_engine.storage.project_store import ProjectItem


class RestoredDocumentPublication(NamedTuple):
    item: ProjectItem
    content: str
    receipt: dict[str, Any]
    checkpoint: _RestoreDocumentCheckpoint


class RenamedRestorePublication(NamedTuple):
    original_id: str
    item: ProjectItem
    content: str
    destination_receipt: dict[str, Any]
    checkpoint: _RestoreAsDocumentCheckpoint


@contextmanager
def publish_restored_document(
    opening: ProjectStore,
    trash_id: str,
    *,
    metadata: dict[str, object] | None,
    take_checkpoint: Callable[[], _RestoreDocumentCheckpoint],
    rollback: Callable[[_RestoreDocumentCheckpoint, Exception], None],
) -> Iterator[RestoredDocumentPublication]:
    """Bind the signed restore before commit and keep its rollback active through observation."""
    checkpoint = None
    try:
        with opening.db.capture_document_mutation("document.restored") as receipt:
            with opening.document_write_transaction():
                checkpoint = take_checkpoint()
                item = opening.restore_trash_document(trash_id, metadata=metadata)
                checkpoint.capture_restore(receipt)
        content = opening.read_document(item.id)[1]
        yield RestoredDocumentPublication(item, content, receipt, checkpoint)
    except Exception as err:
        if checkpoint is not None:
            rollback(checkpoint, err)
        raise


@contextmanager
def publish_renamed_restore(
    opening: ProjectStore,
    trash_id: str,
    *,
    metadata: dict[str, object] | None,
    filename_for: Callable[[str], str],
    take_checkpoint: Callable[[str], _RestoreAsDocumentCheckpoint],
    rollback: Callable[[_RestoreAsDocumentCheckpoint, Exception], None],
) -> Iterator[RenamedRestorePublication]:
    """Publish the destination and source retirement together, with paired compensation."""
    checkpoint = None
    db = opening.db
    if db is None:
        raise RuntimeError("An open encrypted project store is required")
    try:
        with (
            db.capture_document_mutation("document.written") as destination,
            db.capture_document_mutation("document.deleted") as retirement,
            opening.document_write_transaction(),
        ):
            if isinstance(opening, ProjectStore):
                original_id = opening.read_trash_original_document_id(trash_id)
            else:
                original_id = opening._trash_row(trash_id)["original_id"]
            original_path = Path(original_id)
            filename = filename_for(original_path.stem or "document")
            if not Path(filename).suffix and original_path.suffix:
                filename = f"{filename}{original_path.suffix}"
            relative_path = document_label(*original_path.parts[:-1], filename)
            checkpoint = take_checkpoint(relative_path)
            item = opening.restore_trash_document_as(trash_id, relative_path, metadata=metadata)
            checkpoint.capture_restore_as(destination, retirement)
        content = opening.read_document(item.id)[1]
        yield RenamedRestorePublication(original_id, item, content, destination, checkpoint)
    except Exception as err:
        if checkpoint is not None:
            rollback(checkpoint, err)
        raise
