"""Pure rules behind document identity query intents.

``sqlite_store`` resolves a caller's document reference with a different
exact-ID / label / deletion-state precedence per intent (current-label
mutation, exact forensic read, trash restore, restore-as source, historical
restore, rename compensation).  The SQL for each intent stays in the store as
a named resolver; this module holds only the decisions that need no
connection, so they can be tested without one and cannot quietly adopt
another intent's semantics.

* ``choose_current_history_target`` -- the current-label history read's rule
  for a permanently deleted resolution: follow an active owner of the retired
  document's last label, else keep the retired document only when the caller
  named its exact ID, else report no history.  The forensic history read never
  uses this rule.
* ``HistoricalRestorePlan`` / ``historical_restore_ownership_refusal`` /
  ``build_historical_restore_metadata`` -- the historical restore's typed
  plan, decided inside the restore's one write transaction: the version's
  owner must be the exact-precedence target (else the refusal message), and
  the restore metadata stamps the restoring actor, the historical content
  origin and the version it restores from over the caller's metadata.  The
  write that follows, in the same transaction, re-checks that the version
  belongs to the document it lands in.
* ``WriteTargetResolution`` / ``is_explicit_rename_request`` -- the
  current-label write target: the immutable document a write lands in, the
  label it leaves, whether a fresh reuse ID was minted, and the named rule
  (``WRITE_TARGET_RULES``) that decided it.  The store's two stages (exact
  active ID, then the label resolver) gather the facts lazily and return it.
* ``CURRENT_LABEL_TIERS`` / ``CurrentLabelResolution`` -- the current-label
  (presentation) reference lookup behind ``_resolve_document_id``: the
  ordered deletion-state tiers it walks, the three steps tried in each tier,
  and the typed result naming the rule (``CURRENT_LABEL_RULES``) that
  decided it.  The store keeps each tier's SQL verbatim and walks the table.

Reference modes
---------------

The store answers "which document does this reference mean" in the modes
below.
They are deliberately different and must not be substituted for each other;
a mode that looks more lenient can rebind a basket source or mutate a
different document after a label is reused.

exact identity (``_resolve_exact_document_id``)
    The immutable ID in any deletion state, permanently deleted included,
    and nothing else.  A primary key: at most one row, never ambiguous.

exact precedence (``_resolve_document_id_with_exact_precedence``)
    Exact identity, else current label.

current label (``_plan_current_label_reference``, ``_resolve_document_id``)
    ``CURRENT_LABEL_TIERS`` in order.  In a tier: the exact ID unless it was
    renamed away from the reference, then the newest other holder of the
    reference in the tier, then the newest label holder.  Several holders:
    the newest ``updated_at`` wins and a tie goes to the greater
    ``document_id``, so it is never ambiguous.  Permanently deleted rows are
    never returned; an unresolved reference is passed through unchanged.

historical ownership (``_resolve_legacy_label_chronology``, rules in ``_label_chronology``)
    Legacy basket references only, at the reference's capture time: exact
    identity (a live document started by then, or a permanently deleted one
    whose tenure reaches the capture), then the unique half-open tenure owner,
    then (untimed capture only) a sole live candidate.  No unique owner, or
    an invalid capture, is ``ambiguous``; no candidate is ``missing``;
    candidate order never changes the verdict.

current-label write (``_plan_write_target``)
    ``WRITE_TARGET_RULES`` in order.  Ties among label holders follow the
    current-label order; a label whose holder was permanently deleted or
    renamed away from it, with no live successor, gets a fresh reuse ID
    instead of writing into the old document.

The per-intent lifecycle resolvers (logical delete, trash restore and
recovery, restore-as source, historical restore, rename compensation and the
two history reads) are listed with their callers in the store.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


def choose_current_history_target(
    document_id: str,
    resolved_id: str,
    active_successor_id: str | None,
) -> str | None:
    """Pick the current-label history target for a permanently deleted resolution."""
    if active_successor_id is not None:
        return active_successor_id
    if document_id == resolved_id:
        return resolved_id
    return None


@dataclass(frozen=True)
class HistoricalRestorePlan:
    """What a historical restore writes, read inside its write transaction.

    ``target_document_id`` is the exact-precedence resolution of
    ``requested_reference`` and owns ``version_id``; ``target_label`` is its
    current label, else the reference; ``content`` is the version's text.
    """

    requested_reference: str
    version_id: str
    target_document_id: str
    target_label: str
    content: str
    restoring_actor: str
    historical_origin: Any


def historical_restore_ownership_refusal(
    version_id: str,
    version_owner_id: Any,
    target_document_id: str,
    requested_reference: str,
) -> str | None:
    """Return the refusal message when the target does not own the version."""
    if version_owner_id == target_document_id:
        return None
    return (
        f"Version {version_id!r} belongs to document {version_owner_id!r}, "
        f"not target document {requested_reference!r}"
    )


def build_historical_restore_metadata(
    plan: HistoricalRestorePlan,
    metadata: dict | None,
    new_operation_id: Callable[[], str],
) -> dict:
    """Stamp the restore's provenance over the caller's metadata, in a fixed key order."""
    restore_meta = dict(metadata or {})
    restore_meta["origin_actor_kind"] = plan.restoring_actor
    restore_meta["actor_kind"] = plan.restoring_actor
    restore_meta["restored_content_origin_actor"] = plan.historical_origin
    restore_meta["operation"] = "restore"
    restore_meta["is_restore"] = True
    restore_meta["restored_from_version_id"] = plan.version_id
    restore_meta["target_version_id"] = plan.version_id
    if "restore_operation_id" not in restore_meta:
        restore_meta["restore_operation_id"] = new_operation_id()
    return restore_meta


# The rules a current-label write target can be decided by, in the order the
# store tries them.  ``exact_*`` rules apply when the reference is an active
# document's exact ID; the rest follow the label resolver.  The two
# refusals (an owned label requested under another label, a trashed owner)
# raise instead of returning a resolution.
WRITE_TARGET_RULES: tuple[str, ...] = (
    "exact_recorded_operation",
    "exact_explicit_rename",
    "exact_renamed_away_label_successor",
    "exact_renamed_away_reuse",
    "exact_renamed_away_relabel",
    "exact_relabel",
    "exact_keep_label",
    "trashed_renamed_away_reuse",
    "retired_reuse",
    "label_recorded_operation",
    "label_rename_back",
    "label_renamed_away_reuse",
    "label_owner",
    "new_document",
)


@dataclass(frozen=True)
class WriteTargetResolution:
    """Where a current-label write lands and which rule decided it."""

    document_id: str
    effective_label: str
    reused: bool
    rule: str

    def __post_init__(self) -> None:
        if self.rule not in WRITE_TARGET_RULES:
            raise ValueError(f"unknown write target rule: {self.rule!r}")

    def as_tuple(self) -> tuple[str, str, int]:
        """The ``(target_doc_id, effective_label, target_is_reused)`` triple."""
        return self.document_id, self.effective_label, 1 if self.reused else 0


@dataclass(frozen=True)
class CurrentLabelTier:
    """One deletion-state tier of the current-label reference lookup.

    ``deletion_states`` is the tier's row scope; ``trashed_first`` orders a
    mixed tier's candidates with trashed rows before active ones, ahead of
    the shared newest-``updated_at``-then-greater-``document_id`` order.
    """

    name: str
    deletion_states: tuple[str, ...]
    trashed_first: bool

    def rule(self, step: str) -> str:
        """The rule name for ``step`` (one of ``CURRENT_LABEL_STEPS``) in this tier."""
        if step not in CURRENT_LABEL_STEPS:
            raise ValueError(f"unknown current-label step: {step!r}")
        return f"{self.name}_{step}"


# The tiers the current-label lookup walks, in order.  Within each tier the
# store tries ``CURRENT_LABEL_STEPS`` in order:
#   exact_id         -- the reference is the immutable ID of a row in the
#                       tier and that row was not renamed away from it;
#   label_successor  -- the reference is such an ID but was renamed away:
#                       the newest other row in the tier now labelled with it;
#   label            -- the newest row in the tier labelled with the
#                       reference.
# A renamed-away ID with no successor falls through to its tier's label step.
# The ``live`` tier repeats the first two over their union with trashed rows
# first.  When all reads see one snapshot it cannot decide anything the first
# two tiers did not, and it is kept exactly as it was.  Nothing matching
# yields ``unresolved_passthrough``: the reference itself.
CURRENT_LABEL_TIERS: tuple[CurrentLabelTier, ...] = (
    CurrentLabelTier("active", ("active",), False),
    CurrentLabelTier("trashed", ("trashed",), False),
    CurrentLabelTier("live", ("active", "trashed"), True),
)

CURRENT_LABEL_STEPS: tuple[str, ...] = ("exact_id", "label_successor", "label")

CURRENT_LABEL_UNRESOLVED_RULE = "unresolved_passthrough"

CURRENT_LABEL_RULES: tuple[str, ...] = tuple(
    tier.rule(step) for tier in CURRENT_LABEL_TIERS for step in CURRENT_LABEL_STEPS
) + (CURRENT_LABEL_UNRESOLVED_RULE,)


@dataclass(frozen=True)
class CurrentLabelResolution:
    """The document a current-label reference means today and the rule that decided it."""

    document_id: str
    rule: str

    def __post_init__(self) -> None:
        if self.rule not in CURRENT_LABEL_RULES:
            raise ValueError(f"unknown current-label rule: {self.rule!r}")


def is_explicit_rename_request(metadata: Any) -> bool:
    """Whether write metadata asks for a rename of the exact target."""
    return bool(
        isinstance(metadata, dict)
        and (
            metadata.get("is_rename")
            or metadata.get("operation") == "rename"
            or metadata.get("original_label")
            or metadata.get("rename_target_document_id")
        )
    )
