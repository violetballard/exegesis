"""Pure evidence rules for saved document versions and proposal decisions."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

Verifier = Callable[[str], bool]


def is_model_authored(version: Mapping[str, Any]) -> bool:
    """A saved version whose verified authorship names a model run."""
    return bool((version.get("authorship") or {}).get("model_run_id"))


def _accepted_into_version(proposal: Mapping[str, Any], version: Mapping[str, Any], evidence: Mapping[str, Any]) -> bool:
    return (proposal.get("status") == "accepted"
        and proposal.get("resulting_version_id") == version["version_id"]
        and proposal.get("model_run_id") == evidence["model_run_id"]
        and proposal.get("instruction_message_id") == evidence.get("instruction_message_id"))


def link_accepted_proposals(version: dict[str, Any], proposals: Iterable[Mapping[str, Any]],
                            verify_proposal_link: Verifier) -> None:
    """Attach the accepted, verified proposals that produced a model-authored version.

    A proposal links only when it was accepted into this exact version by the
    same model run and instruction its authorship evidence names, and the
    engine verifies the proposal link. The link check runs only for proposals
    that already match.
    """
    evidence = version["authorship"]
    linked = [p for p in proposals if _accepted_into_version(p, version, evidence)
        and verify_proposal_link(p["proposal_id"])]
    version["proposal_ids"] = sorted({p["proposal_id"] for p in linked})
    version["base_version_ids"] = sorted({p["base_version_id"] for p in linked if p.get("base_version_id")})


def rejection_is_verified(proposal: Mapping[str, Any], verify_proposal_link: Verifier) -> bool:
    """A rejected proposal with verified run evidence that saved nothing.

    The proposal verifier checks its model-run link in the same store snapshot.
    """
    return bool(verify_proposal_link(proposal["proposal_id"])
        and proposal.get("model_run_id")
        and proposal.get("decision_actor") and proposal.get("decided_at")
        and proposal.get("resulting_version_id") is None)


def rejected_decision_record(proposal: Mapping[str, Any], run: Mapping[str, Any] | None, *, verified: bool) -> dict[str, Any]:
    """The history row for one rejected proposal and the model run it names, if found."""
    metadata = (run or {}).get("metadata") or {}
    return {**proposal, "verified": verified, "origin": "model" if run is not None else None,
        "model_id": (run or {}).get("model_id"),
        "provider": metadata.get("producing_provider") or metadata.get("provider"),
        "runtime": metadata.get("producing_runtime") or metadata.get("runtime")}


def history_parent_ids(row: Mapping[str, Any]) -> tuple[str, ...]:
    """Read parent IDs from the first available history field."""
    for source, key in ((row, "parent_version_ids"), (row.get("authorship") or {}, "parent_version_ids"), (row, "base_version_ids")):
        if key in source:
            values = source[key]
            if isinstance(values, (list, tuple)) and all(isinstance(value, str) and value for value in values):
                return tuple(dict.fromkeys(values))
            return ()
    return ()


def same_document_display_parent(parent: object, child: object) -> dict[str, Any] | None:
    """The parent's id and content for display, only when both versions belong to one document."""
    if not (isinstance(parent, dict) and isinstance(child, dict)):
        return None
    document_id = parent.get("document_id")
    if not document_id or document_id != child.get("document_id"):
        return None
    return {key: parent[key] for key in ("version_id", "content")}
