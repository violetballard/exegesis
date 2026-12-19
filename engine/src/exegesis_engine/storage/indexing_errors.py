"""Typed outcomes of the canonical indexing queue that callers act on."""

from __future__ import annotations


class IndexingClaimLostError(ValueError):
    """A worker's claim on an indexing job is gone, so its result or renewal was not applied.

    Raised when the job's revision changed, its lease expired or moved to
    another owner, or (on renewal) the job no longer exists.  It is a
    ``ValueError`` so existing callers keep working; a worker tells a lost
    claim from any other refusal by this type, never by the message text.
    """



class InvalidIndexingRuntimeStateError(ValueError):
    """The job's authoritative runtime metadata is unreadable or invalid."""
