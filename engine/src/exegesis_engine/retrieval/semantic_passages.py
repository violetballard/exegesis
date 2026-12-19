"""Verified local Nomic windows, persisted only inside the encrypted project."""
from __future__ import annotations

import hashlib
import math
from collections.abc import Iterable, Iterator, Sequence
from typing import Any, Protocol

from exegesis_engine.rag.manifest import NOMIC_Q8_SHA256
from exegesis_engine.retrieval.rag.vector_records import embedding_problem


PASSAGE_KEY_PREFIX = "nomic_passages_v1:"


class PassageStore(Protocol):
    """The project-metadata surface of the encrypted store that passage windows use."""

    def set_project_metadata(self, key: str, value: Any) -> None: ...

    def remove_project_metadata_with_prefix(self, prefix: str, keep: Iterable[str] = ()) -> int: ...

    def iter_project_metadata_many(self, keys: Iterable[str]) -> Iterator[tuple[str, Any]]: ...


def _content_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def passage_cache_key(text: str) -> str:
    return PASSAGE_KEY_PREFIX + _content_sha256(text)


def _validated_rows(text: str, value: object, content_sha256: str) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, dict) or value.get("model_sha256") != NOMIC_Q8_SHA256:
        return ()
    rows = value.get("passages")
    if not isinstance(rows, list) or not rows:
        return ()
    end = 0
    for row in rows:
        if not isinstance(row, dict) or type(row.get("start")) is not int or type(row.get("end")) is not int:
            return ()
        if row["start"] != end or not end < row["end"] <= len(text):
            return ()
        vector = row.get("embedding")
        if not isinstance(vector, list) or embedding_problem(vector) is not None:
            return ()
        end = row["end"]
    if end != len(text) or value.get("content_sha256") != content_sha256:
        return ()
    return tuple(rows)


def validated_passages(text: str, value: object) -> tuple[dict[str, Any], ...]:
    """Return the stored windows of text, or () unless they verify against it exactly."""
    return _validated_rows(text, value, _content_sha256(text))


def store_passages(db: PassageStore, text: str, windows: Iterable[tuple[str, Sequence[float]]]) -> None:
    rows, offset = [], 0
    for body, embedding in windows:
        if not isinstance(body, str) or text[offset:offset + len(body)] != body:
            raise ValueError("Nomic passage does not match its canonical source")
        rows.append({"start": offset, "end": offset + len(body), "embedding": list(embedding)})
        offset += len(body)
    content_sha256 = _content_sha256(text)
    value = {"model_sha256": NOMIC_Q8_SHA256, "content_sha256": content_sha256, "passages": rows}
    if not _validated_rows(text, value, content_sha256):
        raise ValueError("Nomic passages must cover the exact source with valid vectors")
    db.set_project_metadata(PASSAGE_KEY_PREFIX + content_sha256, value)


def prune_passages(db: PassageStore, current_texts: Iterable[str]) -> int:
    """Remove the stored windows of every text that is no longer a current index source."""
    keep = {passage_cache_key(text) for text in current_texts if text.strip()}
    return db.remove_project_metadata_with_prefix(PASSAGE_KEY_PREFIX, keep)


# Rows read per store borrow when streaming the cache.  A borrow holds the
# project store lock, so it is released between chunks: a caller's checks run
# outside it and a suspended iterator holds neither the lock nor a read-only
# context.  At most one chunk of decoded window vectors is held at a time.
PASSAGE_CACHE_CHUNK = 32


def _passage_cache_keys(texts: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(passage_cache_key(text) for text in texts if text.strip()))


def iter_passage_cache(db: PassageStore, texts: Iterable[str]) -> Iterator[tuple[str, Any]]:
    """Yield (key, decoded value) for each stored text, one bounded chunk at a time.

    Each chunk of rows is read and decoded in one read-only store borrow that
    is closed before any of its rows is yielded, so the store lock is never
    held while the caller checks a row, and a caller that keeps only the
    outcome of each row holds at most one chunk of window vectors at once.
    Rows of different chunks may come from different store images; a row
    missing from a later image is simply not yielded.
    """
    keys = _passage_cache_keys(texts)
    for offset in range(0, len(keys), PASSAGE_CACHE_CHUNK):
        # Exhaust the store's iterator so its borrow ends before yielding.
        chunk = list(db.iter_project_metadata_many(keys[offset:offset + PASSAGE_CACHE_CHUNK]))
        yield from chunk


def load_passage_cache(db: PassageStore, texts: Iterable[str]) -> dict[str, Any]:
    """Return the decoded value of each stored text, read in one store borrow."""
    keys = _passage_cache_keys(texts)
    if not keys:
        return {}
    return dict(db.iter_project_metadata_many(keys))


def best_passage(text: str, value: object, query_embedding: Sequence[float]) -> tuple[int, int] | None:
    rows = validated_passages(text, value)
    if not rows:
        return None
    if embedding_problem(query_embedding) is not None:
        return None
    norm = math.hypot(*query_embedding)
    rows = [row for row in rows if text[row["start"]:row["end"]].strip()]
    if not rows:
        return None
    def similarity(row):
        vector = row["embedding"]
        vector_norm = math.hypot(*vector)
        return math.fsum((a / norm) * (b / vector_norm) for a, b in zip(query_embedding, vector))
    row = max(rows, key=similarity)
    start, end = row["start"], row["end"]
    body = text[start:end]
    start += len(body) - len(body.lstrip())
    end -= len(body) - len(body.rstrip())
    return (start, end) if start < end else None
