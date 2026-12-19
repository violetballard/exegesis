"""Status vocabularies and string coercion shared by the trust store.

This module owns the closed vocabularies the encrypted trust store writes and
reads: document deletion states, basket lifecycle and lifecycle-event
statuses, the two context-eligibility allowlists, and the indexing-queue job
and queue-event statuses.  It also owns ``coerce_str``, the exact-``str``
coercion the store and its support-source normalizers apply to persisted or
caller-supplied labels.

It is pure: no database, filesystem, environment or lock access.
:mod:`exegesis_engine.storage.sqlite_store` binds every historical name to
the same objects, so ``CONTEXT_ELIGIBLE_*`` keep their public import path and
the underscore names stay importable there.  These labels are persisted in
encrypted rows and support data, so a value must not be renamed or removed
without a migration.
"""

from __future__ import annotations

from typing import Any


DOCUMENT_DELETION_STATES = {"active", "trashed", "permanently_deleted"}
BASKET_LIFECYCLE_STATUSES = {
    "current",
    "changed",
    "trashed",
    "restored",
    "source_deleted",
    "needs_review",
}
BASKET_LIFECYCLE_EVENT_STATUSES = BASKET_LIFECYCLE_STATUSES | {"removed"}
# The two allowlists that decide whether a basket record may reach normal
# context assembly, published so callers outside the store consult them
# instead of hand-writing the complement.  A denylist written elsewhere drifts
# the moment a state is added here, and it drifts silently in the unsafe
# direction: an unlisted state reads as eligible.  Both are allowlists, so an
# unrecognised value is withheld rather than admitted.
#
# The two vocabularies are separate on purpose.  A basket item's own lifecycle
# status comes from ``BASKET_LIFECYCLE_STATUSES``; the deletion state of the
# document it was sourced from comes from ``DOCUMENT_DELETION_STATES``.
CONTEXT_ELIGIBLE_BASKET_LIFECYCLE_STATUSES = frozenset({"current", "changed", "restored"})
CONTEXT_ELIGIBLE_DOCUMENT_DELETION_STATES = frozenset({"active"})
INDEXING_QUEUE_STATUSES = {
    "pending",
    "running",
    "stale",
    "interrupted",
    "current",
    "complete",
    "quarantined",
}
INDEXING_QUEUE_TERMINAL_STATUSES = {"current", "complete"}
INDEXING_QUEUE_RESUMABLE_STATUSES = {"pending", "stale", "interrupted"}
INDEXING_QUEUE_CLAIM_COMPLETION_STATUSES = (
    INDEXING_QUEUE_TERMINAL_STATUSES | {"stale", "interrupted"}
)
INDEXING_QUEUE_EVENT_STATUSES = INDEXING_QUEUE_STATUSES | {
    "claim_renewed",
    "resume_claimed",
}


def coerce_str(val: Any) -> str:
    if val is None:
        return ""
    if not isinstance(val, str):
        val = str(val)
    if type(val) is not str:
        val = "".join([val])
    return val
