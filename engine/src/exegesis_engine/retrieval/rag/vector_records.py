"""Vector records, search results and the index protocol.

This module holds what every vector adapter shares: the validated record
shape, the search result, the protocol the index worker and retrieval service
program against, the query check and the cosine score.  It opens no database
and loads no native code.
"""
from __future__ import annotations

import math
import struct
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from exegesis_engine.rag.manifest import (
    NOMIC_DOCUMENT_PREFIX,
    NOMIC_EMBEDDING_DIMENSION,
    NOMIC_Q8_MODEL_NAME,
)


def _serialize_f32(vec: tuple[float, ...]) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def embedding_problem(values: object) -> str | None:
    """Name the first rule a stored or query vector breaks, or return None.

    The one statement of what a pinned-model vector is: a tuple or list of
    plain ints and floats (bool excluded), non-empty, finite, with
    ``NOMIC_EMBEDDING_DIMENSION`` values and a non-zero, finite magnitude
    (cosine similarity is undefined for a zero vector, and sqlite-vec
    returns a NULL distance for one).  The result is one of ``"type"``,
    ``"numeric"``, ``"empty"``, ``"finite"``, ``"dimension"`` or
    ``"magnitude"``; callers choose their own exception and wording.
    """
    if not isinstance(values, (tuple, list)):
        return "type"
    if not all(type(value) in (int, float) for value in values):
        return "numeric"
    if not values:
        return "empty"
    try:
        finite = all(math.isfinite(value) for value in values)
    except OverflowError:  # an int too large for a float
        finite = False
    if not finite:
        return "finite"
    if len(values) != NOMIC_EMBEDDING_DIMENSION:
        return "dimension"
    if not 0 < math.hypot(*values) < math.inf:
        return "magnitude"
    return None


def _check_identifier(value: object, label: str) -> None:
    """Require a non-blank string without null bytes (job and source ids)."""
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string, got {type(value).__name__}")
    if "\x00" in value:
        raise ValueError(f"{label} cannot contain null bytes")
    if not value.strip():
        raise ValueError(f"{label} cannot be empty or whitespace only")


def _check_record_fields(record: "RagVectorRecord") -> None:
    """Every rule a document vector record must satisfy, in one place.

    Run when a record is built and again by the adapters before a write, so a
    record changed after construction is still refused.
    """
    _check_identifier(record.job_id, "record.job_id")
    _check_identifier(record.source_id, "record.source_id")
    problem = embedding_problem(record.embedding)
    if problem == "type":
        raise TypeError(f"record.embedding must be a tuple or list, got {type(record.embedding).__name__}")
    if problem == "numeric":
        raise TypeError("record.embedding must contain only numeric values")
    if problem == "empty":
        raise ValueError("RAG vector records require a non-empty embedding")
    if problem == "finite":
        raise ValueError("RAG vector records require finite embedding values")
    if not isinstance(record.model_name, str):
        raise TypeError(f"record.model_name must be a string, got {type(record.model_name).__name__}")
    if record.model_name != NOMIC_Q8_MODEL_NAME:
        raise ValueError("RAG vector records must use the pinned Q8 Nomic model")
    if not isinstance(record.prefix, str):
        raise TypeError(f"record.prefix must be a string, got {type(record.prefix).__name__}")
    if record.prefix != NOMIC_DOCUMENT_PREFIX:
        raise ValueError("RAG document vectors must use the Nomic document prefix")
    if problem == "dimension":
        raise ValueError(
            f"RAG vector records require {NOMIC_EMBEDDING_DIMENSION}-dimensional embeddings for the pinned Q8 Nomic model, got {len(record.embedding)}"
        )
    if problem == "magnitude":
        raise ValueError("RAG vector records require an embedding with a non-zero, finite magnitude")


@dataclass(frozen=True)
class RagVectorRecord:
    job_id: str
    source_id: str
    embedding: tuple[float, ...]
    model_name: str = NOMIC_Q8_MODEL_NAME
    prefix: str = NOMIC_DOCUMENT_PREFIX

    def __post_init__(self) -> None:
        _check_record_fields(self)

    @classmethod
    def from_stored_row(
        cls,
        job_id: str,
        source_id: str,
        embedding: tuple[float, ...],
        model_name: str,
        prefix: str,
    ) -> "RagVectorRecord":
        """Rebuild a record from the values of one stored vector row.

        A list embedding becomes a tuple; every other value goes through the
        constructor unchanged, so a row with another model, another prefix or
        an invalid embedding raises exactly as a new record would.
        """
        return cls(
            job_id=job_id,
            source_id=source_id,
            embedding=tuple(embedding) if isinstance(embedding, (list, tuple)) else embedding,
            model_name=model_name,
            prefix=prefix,
        )



def _validate_record(record: object) -> None:
    """Refuse anything that is not a ``RagVectorRecord`` meeting every record rule."""
    if not isinstance(record, RagVectorRecord):
        raise TypeError(f"record must be a RagVectorRecord, got {type(record).__name__}")
    _check_record_fields(record)


@dataclass(frozen=True)
class RagVectorSearchResult:
    record: RagVectorRecord
    score: float


class RagVectorIndex(Protocol):
    """Everything the index worker, the retrieval service and the client call on a vector index.

    ``search_documents`` ranks only the documents whose source id is in
    ``source_ids`` when it is given, so ``limit`` counts candidates and a
    nearer document outside them cannot take a candidate's place.

    ``fence_path`` is the file whose sibling lock fences terminal writes
    across processes, or None for an index that lives only in this process
    (the worker then fences by object identity).  ``has_stored_vectors``
    answers without creating tables.  An adapter that caches native-library
    resolution may also offer ``reset_extension_cache``, which the worker
    calls before a retry when present; it is not part of this protocol.
    """

    @property
    def fence_path(self) -> Path | None: ...

    def upsert_document(self, record: RagVectorRecord) -> bool: ...

    def delete_source(self, source_id: str) -> int: ...

    def search_documents(
        self,
        query_embedding: tuple[float, ...],
        *,
        limit: int = 10,
        source_ids: Iterable[str] | None = None,
    ) -> list[RagVectorSearchResult]: ...

    def get_legacy_job_ids(
        self,
        target_model_name: str,
        target_prefix: str,
    ) -> list[str]: ...

    def has_stored_vectors(self) -> bool: ...


def _validate_query_embedding(query_embedding: tuple[float, ...], limit: int) -> None:
    problem = embedding_problem(query_embedding)
    if problem == "type":
        raise TypeError(f"query_embedding must be a tuple or list, got {type(query_embedding).__name__}")
    if problem == "numeric":
        raise TypeError("query_embedding must contain only numeric values")
    if problem == "empty":
        raise ValueError("RAG vector search requires a non-empty query embedding")
    if problem == "finite":
        raise ValueError("RAG vector search requires finite query embedding values")
    if problem == "dimension":
        raise ValueError(
            f"RAG vector search requires a {NOMIC_EMBEDDING_DIMENSION}-dimensional query embedding, got {len(query_embedding)}"
        )
    if problem == "magnitude":
        raise ValueError("RAG vector search requires a query embedding with a non-zero, finite magnitude")
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise TypeError(f"limit must be an integer, got {type(limit).__name__}")
    if limit < 1:
        raise ValueError("RAG vector search limit must be at least 1")


def _source_filter(source_ids: Iterable[str] | None) -> frozenset[str] | None:
    """Check a search's candidate source ids; None means every document.

    A single string is refused rather than read as a set of characters, and
    every id must be a valid identifier.
    """
    if source_ids is None:
        return None
    if isinstance(source_ids, (str, bytes)):
        raise TypeError("source_ids must be a collection of source ids, not a single string")
    sources = frozenset(source_ids)
    for source_id in sources:
        _check_identifier(source_id, "source_ids item")
    return sources


def _cosine_similarity(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    left_norm = sum(value * value for value in left) ** 0.5
    right_norm = sum(value * value for value in right) ** 0.5
    if left_norm == 0 or right_norm == 0:
        return 0.0
    dot = sum(
        left_value * right_value
        for left_value, right_value in zip(left, right, strict=True)
    )
    similarity = dot / (left_norm * right_norm)
    return max(-1.0, min(1.0, similarity))
