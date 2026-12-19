"""Typed producing-run and proposal facts for model-authored mutations.

A model-authored mutation (a draft, rewrite, patch, block insertion, or a
lifecycle/anchor operation that names a producing run) is admitted only when
its claims agree with the stored evidence.  The trust store reconciles three
things, in this order:

1. **Proposal linkage** -- when the mutation names a ``proposal_id``, the
   stored proposal row is loaded once into an immutable :class:`ProposalFacts`
   and checked against the mutation (document, model run, instruction).
   ``proposal_attribution_fills`` performs that check and returns the
   ``model_run_id``/``instruction_message_id`` a model mutation that omits
   them takes from the proposal.
2. **Producing-run identity** -- for a model-authored mutation the stored
   model run is loaded into an immutable :class:`ProducingRunFacts` (the
   store validates its active instruction message and link before building
   it, and caches it only after that validation, within the caller's
   transaction).  ``producing_run_attribution`` refuses conflicting
   explicit claims and returns the actual producing identity (model id,
   provider/runtime evidence, instruction id/session/hash) the mutation
   carries from then on.  An explicit ``None`` claim counts as "not claimed";
   a claimed provider or runtime with no evidence in the run is refused.
3. **Canonical output binding** -- unless the operation is one of
   :data:`OUTPUT_BINDING_EXEMPT_OPERATIONS`, the persisted content must bind
   to the run's canonical output digest.  The rule depends on the proposal:
   ``verify_whole_document_output_binding`` (rangeless draft/rewrite),
   ``verify_ranged_output_binding`` (patch or any ranged proposal, including
   block-insertion framing), ``verify_other_proposal_output_binding`` (any
   other proposal type) and ``verify_unproposed_output_binding`` (no
   proposal).

The outcome is one immutable :class:`ProducingReconciliation`: the proposal
and producing-run facts that were read, which output-binding rule applied,
and the reconciled attribution as an ordered sequence of key assignments.
Reconciliation reads the mutation's claims and never changes them; a caller
whose payload, metadata or span must carry the reconciled identity applies
the result explicitly (``apply_to``) or reads the keys it copies (``get`` /
``updates``).  Applying the assignments in their recorded order yields the
same keys, values and key order the in-place reconciliation used to leave
behind, and a refused reconciliation leaves the claims untouched.

Everything here is pure: no database, filesystem, environment or lock
access.  :mod:`exegesis_engine.storage.sqlite_store` keeps the SQL (proposal
and model-run reads, instruction message/link resolution, the ranged
proposal's base-content fallback chain) and the transaction.  Error messages
are part of the observable contract and are unchanged.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence


# Operations whose model attribution is checked against the producing run but
# whose persisted content is not bound to the run's output: they carry no
# model-produced text (lifecycle transitions, renames and segment anchors).
OUTPUT_BINDING_EXEMPT_OPERATIONS = frozenset(
    {
        "logical_delete",
        "permanent_delete",
        "trash",
        "restore",
        "rename",
        "segment_anchor",
    }
)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ProposalFacts:
    """One stored proposal row, as read for reconciliation.

    ``metadata`` is the decoded JSON value of the row's metadata column
    (``{}`` when empty or undecodable); it is not guaranteed to be a dict and
    is never mutated.
    """

    proposal_id: Any
    model_run_id: Any
    instruction_message_id: Any
    document_id: Any
    base_version_id: Any
    proposal_type: Any
    proposed_content: Any
    affected_start_char: Any
    affected_end_char: Any
    diff_text: Any
    metadata: Any

    @classmethod
    def from_row(cls, proposal_id: Any, row: Sequence) -> "ProposalFacts":
        """Build facts from ``SELECT model_run_id, instruction_message_id,
        document_id, base_version_id, proposal_type, proposed_content,
        affected_start_char, affected_end_char, diff_text, metadata``."""
        p_run_id, p_inst_id, p_doc_id, p_base_v_id, p_type, p_proposed_content, p_start, p_end, p_diff, p_meta_raw = row
        try:
            p_meta = json.loads(p_meta_raw) if p_meta_raw else {}
        except Exception:
            p_meta = {}
        return cls(
            proposal_id=proposal_id,
            model_run_id=p_run_id,
            instruction_message_id=p_inst_id,
            document_id=p_doc_id,
            base_version_id=p_base_v_id,
            proposal_type=p_type,
            proposed_content=p_proposed_content,
            affected_start_char=p_start,
            affected_end_char=p_end,
            diff_text=p_diff,
            metadata=p_meta,
        )

    @property
    def is_ranged(self) -> bool:
        return self.affected_start_char is not None and self.affected_end_char is not None

    @property
    def output_binding_kind(self) -> str:
        """``whole_document``, ``ranged`` or ``other``.

        A draft or rewrite that declares an affected character range replaces
        only that span, exactly like a patch.  Only a rangeless one stands for
        the whole document.
        """
        if self.proposal_type in ("draft", "rewrite") and not self.is_ranged:
            return "whole_document"
        if self.proposal_type == "patch" or self.is_ranged:
            return "ranged"
        return "other"


@dataclass(frozen=True)
class ProducingRunFacts:
    """The immutable identity of a validated producing model run.

    Built only after the store has verified the run's instruction message and
    link are active and consistent with the run's session and hash.
    ``provider`` and ``runtime`` are the run's own recorded evidence (stripped,
    ``None`` when absent or blank); they are never inferred from a claim.
    """

    model_run_id: Any
    model_id: Any
    instruction_message_id: Any
    session_id: Any
    instruction_hash: Any
    output_hash: Any
    output_text: Any
    provider: str | None
    runtime: str | None

    def canonical_output_digest(self) -> Any:
        """The persisted output hash, or the digest of the output text when no
        hash was stored.  A stored empty hash is returned as-is (and refused by
        the caller)."""
        canonical_run_hash = self.output_hash
        if canonical_run_hash is None and self.output_text is not None:
            canonical_run_hash = _sha256_text(self.output_text)
        return canonical_run_hash


# How a reconciled mutation's persisted content was bound to its producing
# run.  ``not_model_authored``: no producing run was required, so neither the
# run nor the output was checked.  ``exempt``: the run's identity was checked
# but the operation is in OUTPUT_BINDING_EXEMPT_OPERATIONS.  The other four
# name the binding rule that verified the content.
OUTPUT_BINDING_OUTCOMES = frozenset(
    {
        "not_model_authored",
        "exempt",
        "unproposed",
        "whole_document",
        "ranged",
        "other",
    }
)


@dataclass(frozen=True)
class ProducingReconciliation:
    """The typed outcome of one successful producing-run/proposal
    reconciliation.

    ``attribution`` holds the key assignments reconciliation decided, in the
    order it decided them: first the run/instruction ids a model mutation
    took from its proposal, then the producing run's actual identity.  A key
    may appear once only; a later decision for the same key replaces the
    earlier value but keeps its first position, exactly as successive
    assignments to one dict would.  A key reconciliation did not decide is
    absent, so a missing value stays missing and an explicit claim the run
    agrees with is assigned the run's value.
    """

    proposal: ProposalFacts | None
    run: ProducingRunFacts | None
    output_binding: str
    attribution: tuple[tuple[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if self.output_binding not in OUTPUT_BINDING_OUTCOMES:
            raise ValueError(f"unknown output binding outcome {self.output_binding!r}")
        keys = [key for key, _ in self.attribution]
        if len(keys) != len(set(keys)):
            raise ValueError("reconciled attribution assigns a key more than once")

    @classmethod
    def from_assignments(
        cls,
        *,
        proposal: ProposalFacts | None,
        run: ProducingRunFacts | None,
        output_binding: str,
        assignments: Sequence[Mapping[str, Any]] = (),
    ) -> "ProducingReconciliation":
        """Fold successive assignment mappings into one ordered attribution
        (a later mapping overrides an earlier value in place)."""
        merged: dict[str, Any] = {}
        for step in assignments:
            merged.update(step)
        return cls(
            proposal=proposal,
            run=run,
            output_binding=output_binding,
            attribution=tuple(merged.items()),
        )

    def updates(self) -> dict[str, Any]:
        """A fresh dict of the reconciled assignments, in order."""
        return dict(self.attribution)

    def get(self, key: str, default: Any = None) -> Any:
        for assigned_key, value in self.attribution:
            if assigned_key == key:
                return value
        return default

    def __contains__(self, key: object) -> bool:
        return any(assigned_key == key for assigned_key, _ in self.attribution)

    def apply_to(self, target: dict[str, Any]) -> None:
        """Assign the reconciled attribution onto ``target`` in order."""
        for key, value in self.attribution:
            target[key] = value


def run_evidence_from_metadata(r_meta: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Return the (provider, runtime) evidence recorded in a run's metadata."""
    r_provider = r_meta.get("producing_provider") or r_meta.get("provider")
    if isinstance(r_provider, str):
        r_provider = r_provider.strip() or None
    else:
        r_provider = None

    r_runtime = r_meta.get("producing_runtime") or r_meta.get("runtime")
    if isinstance(r_runtime, str):
        r_runtime = r_runtime.strip() or None
    else:
        r_runtime = None
    return r_provider, r_runtime


def proposal_attribution_fills(
    proposal: ProposalFacts,
    target: Mapping[str, Any],
    *,
    document_id: str | None,
) -> dict[str, Any]:
    """Refuse a mutation whose document, model run or instruction conflicts
    with its proposal, and return the run/instruction ids a model mutation
    that omits them takes from the proposal (``target`` is not changed).

    "Model mutation" here means any of ``content_origin_actor``,
    ``origin_actor_kind`` or ``actor_kind`` is ``"model"``.  This is wider
    than the producing-run gate that follows (``content_origin_actor`` or the
    first non-empty of ``origin_actor_kind``/``actor_kind``); both rules are
    kept exactly as they were.
    """
    p_id = proposal.proposal_id
    p_run_id = proposal.model_run_id
    p_inst_id = proposal.instruction_message_id
    p_doc_id = proposal.document_id
    if document_id is not None and p_doc_id != document_id:
        raise ValueError(f"proposal {p_id!r} belongs to document {p_doc_id!r}, not {document_id!r}")
    if p_run_id and target.get("model_run_id") and target["model_run_id"] != p_run_id:
        raise ValueError(f"proposal model_run_id {p_run_id!r} conflicts with mutation model_run_id {target['model_run_id']!r}")
    if p_inst_id and target.get("instruction_message_id") and target["instruction_message_id"] != p_inst_id:
        raise ValueError(f"proposal instruction_message_id {p_inst_id!r} conflicts with mutation instruction_message_id {target['instruction_message_id']!r}")
    is_model_mutation = (
        target.get("content_origin_actor") == "model"
        or target.get("origin_actor_kind") == "model"
        or target.get("actor_kind") == "model"
    )
    fills: dict[str, Any] = {}
    if is_model_mutation:
        if not target.get("model_run_id") and p_run_id:
            fills["model_run_id"] = p_run_id
        if not target.get("instruction_message_id") and p_inst_id:
            fills["instruction_message_id"] = p_inst_id
    return fills


def producing_run_attribution(
    target: Mapping[str, Any],
    run: ProducingRunFacts,
    *,
    canonical_instruction_id: Callable[[str], str],
) -> dict[str, Any]:
    """Refuse explicit claims in ``target`` that conflict with the producing
    run and return the run's actual identity as ordered key assignments
    (``target`` is not changed).

    Model id and instruction id are always assigned.  Provider, runtime,
    session and instruction hash are assigned only when the run records
    them, so a missing value stays missing.  Every claim is read from
    ``target`` as given; no assignment is visible to a later check.
    ``canonical_instruction_id`` folds the display alias of an app-action
    instruction id before comparison.
    """
    assigned: dict[str, Any] = {}
    r_model_id = run.model_id
    r_inst_id = run.instruction_message_id
    r_sess_id = run.session_id
    r_inst_hash = run.instruction_hash
    r_provider = run.provider
    r_runtime = run.runtime

    if "producing_model_id" in target and target["producing_model_id"] is not None and target["producing_model_id"] != r_model_id:
        raise ValueError(f"producing_model_id {target['producing_model_id']!r} conflicts with producing run model_id {r_model_id!r}")
    if "model_id" in target and target["model_id"] is not None and target["model_id"] != r_model_id:
        if not ("producing_model_id" in target and target["producing_model_id"] == r_model_id):
            raise ValueError(f"model_id {target['model_id']!r} conflicts with producing run model_id {r_model_id!r}")
    assigned["model_id"] = r_model_id

    if "producing_provider" in target and target["producing_provider"] is not None:
        clean_target_prov = str(target["producing_provider"]).strip()
        if r_provider is not None and clean_target_prov != r_provider:
            raise ValueError(f"producing_provider {target['producing_provider']!r} conflicts with producing run provider {r_provider!r}")
        elif r_provider is None and clean_target_prov:
            raise ValueError(f"producing_provider {target['producing_provider']!r} conflicts with producing run; no provider evidence in run")
    if r_provider is not None:
        assigned["producing_provider"] = r_provider

    if "producing_runtime" in target and target["producing_runtime"] is not None:
        clean_target_rt = str(target["producing_runtime"]).strip()
        if r_runtime is not None and clean_target_rt != r_runtime:
            raise ValueError(f"producing_runtime {target['producing_runtime']!r} conflicts with producing run runtime {r_runtime!r}")
        elif r_runtime is None and clean_target_rt:
            raise ValueError(f"producing_runtime {target['producing_runtime']!r} conflicts with producing run; no runtime evidence in run")
    if r_runtime is not None:
        assigned["producing_runtime"] = r_runtime

    if "instruction_message_id" in target and target["instruction_message_id"] is not None:
        can_target = canonical_instruction_id(target["instruction_message_id"])
        can_r = canonical_instruction_id(r_inst_id)
        if can_target != can_r:
            raise ValueError(f"instruction_message_id {target['instruction_message_id']!r} conflicts with producing run instruction_message_id {r_inst_id!r}")
    assigned["instruction_message_id"] = r_inst_id

    if "session_id" in target and target["session_id"] is not None:
        if r_sess_id is not None and target["session_id"] != r_sess_id:
            raise ValueError(f"session_id {target['session_id']!r} conflicts with producing run session_id {r_sess_id!r}")
    if r_sess_id is not None:
        assigned["session_id"] = r_sess_id

    if "instruction_hash" in target and target["instruction_hash"] is not None:
        if r_inst_hash is not None and target["instruction_hash"] != r_inst_hash:
            raise ValueError(f"instruction_hash {target['instruction_hash']!r} conflicts with producing run instruction_hash {r_inst_hash!r}")
    if r_inst_hash is not None:
        assigned["instruction_hash"] = r_inst_hash
    return assigned


def require_canonical_output_digest(run: ProducingRunFacts) -> Any:
    """Return the run's canonical output digest, refusing a run without one."""
    canonical_run_hash = run.canonical_output_digest()
    if not canonical_run_hash:
        raise ValueError(
            f"model-authored mutation requires producing model run {run.model_run_id!r} with persisted canonical output digest"
        )
    return canonical_run_hash


def effective_content_digest(
    content: str | None,
    content_hash: Any,
    target: Mapping[str, Any],
) -> Any:
    """The digest the mutation claims for its persisted content: the explicit
    ``content_hash`` argument, else the target's ``content_hash``, else the
    digest of ``content`` when given."""
    effective_content_hash = content_hash or target.get("content_hash")
    if effective_content_hash is None and content is not None:
        effective_content_hash = _sha256_text(content)
    return effective_content_hash


def verify_unproposed_output_binding(
    run: ProducingRunFacts,
    canonical_run_hash: Any,
    effective_content_hash: Any,
) -> None:
    """Without a proposal the persisted digest must equal the run's digest."""
    m_run_id = run.model_run_id
    if effective_content_hash is None or effective_content_hash != canonical_run_hash:
        raise ValueError(
            f"persisted content digest/hash {effective_content_hash!r} does not match "
            f"canonical model output digest/hash {canonical_run_hash!r} for model run {m_run_id!r}"
        )


def verify_whole_document_output_binding(
    proposal: ProposalFacts,
    run: ProducingRunFacts,
    canonical_run_hash: Any,
    effective_content: str | None,
    effective_content_hash: Any,
) -> None:
    """A rangeless draft/rewrite: content equals the proposed content (or the
    run's output text), and its digest equals both the proposal's and the
    run's canonical digest."""
    p_id = proposal.proposal_id
    p_type = proposal.proposal_type
    p_proposed_content = proposal.proposed_content
    m_run_id = run.model_run_id
    r_out_text = run.output_text
    expected_content = p_proposed_content if p_proposed_content is not None else r_out_text
    expected_hash = (
        hashlib.sha256(expected_content.encode("utf-8")).hexdigest()
        if expected_content is not None
        else canonical_run_hash
    )
    if expected_content is not None and effective_content is not None:
        if effective_content != expected_content:
            raise ValueError(
                f"persisted content does not match {p_type} proposal {p_id!r} proposed_content"
            )
    if expected_hash is not None and effective_content_hash is not None:
        if effective_content_hash != expected_hash:
            raise ValueError(
                f"persisted content digest/hash {effective_content_hash!r} does not match "
                f"canonical {p_type} proposal digest/hash {expected_hash!r} for proposal {p_id!r}"
            )
    if effective_content_hash is not None:
        if effective_content_hash != canonical_run_hash:
            raise ValueError(
                f"persisted content digest/hash {effective_content_hash!r} does not match "
                f"canonical model output digest/hash {canonical_run_hash!r} for model run {m_run_id!r}"
            )


def proposal_block_insert_flag(proposal: ProposalFacts) -> bool:
    """The proposal's stored ``block_insert`` flag (``False`` when absent),
    refusing a non-boolean value."""
    p_meta = proposal.metadata
    block_insert = p_meta.get("block_insert", False) if isinstance(p_meta, dict) else False
    if type(block_insert) is not bool:
        raise ValueError("proposal block_insert must be a boolean")
    return block_insert


def verify_ranged_output_binding(
    proposal: ProposalFacts,
    run: ProducingRunFacts,
    canonical_run_hash: Any,
    *,
    base_content: str | None,
    block_insert: bool,
    effective_content: str | None,
    effective_content_hash: Any,
) -> None:
    """A patch or ranged proposal: every stored replacement text must match
    the run's digest, at least one candidate replacement must, the range must
    fit the base content, and the persisted content must equal a candidate,
    the candidate spliced into the base range, or (for a block insertion) the
    candidate framed from the stored proposal alone."""
    p_id = proposal.proposal_id
    p_type = proposal.proposal_type
    p_proposed_content = proposal.proposed_content
    p_base_v_id = proposal.base_version_id
    p_start = proposal.affected_start_char
    p_end = proposal.affected_end_char
    p_meta = proposal.metadata
    m_run_id = run.model_run_id
    r_out_text = run.output_text
    if p_proposed_content is not None:
        p_prop_hash = hashlib.sha256(p_proposed_content.encode("utf-8")).hexdigest()
        if p_prop_hash != canonical_run_hash:
            raise ValueError(
                f"{p_type} proposal {p_id!r} proposed replacement digest {p_prop_hash!r} "
                f"does not match producing model run {m_run_id!r} output digest {canonical_run_hash!r}"
            )

    if p_meta and isinstance(p_meta, dict):
        for k in ("proposed_text", "replacement_text"):
            v = p_meta.get(k)
            if isinstance(v, str):
                v_hash = hashlib.sha256(v.encode("utf-8")).hexdigest()
                if v_hash != canonical_run_hash:
                    raise ValueError(
                        f"{p_type} proposal {p_id!r} metadata {k!r} digest {v_hash!r} "
                        f"does not match producing model run {m_run_id!r} output digest {canonical_run_hash!r}"
                    )

    raw_candidate_replacements = [c for c in (p_proposed_content, r_out_text) if c is not None]
    if p_meta and isinstance(p_meta, dict):
        for k in ("proposed_text", "replacement_text"):
            v = p_meta.get(k)
            if isinstance(v, str) and v not in raw_candidate_replacements:
                raw_candidate_replacements.append(v)

    candidate_replacements = [
        c for c in raw_candidate_replacements
        if hashlib.sha256(c.encode("utf-8")).hexdigest() == canonical_run_hash
    ]
    if not candidate_replacements and r_out_text is not None:
        if hashlib.sha256(r_out_text.encode("utf-8")).hexdigest() == canonical_run_hash:
            candidate_replacements.append(r_out_text)

    if not candidate_replacements:
        raise ValueError(
            f"model-authored {p_type} mutation requires producing model run {m_run_id!r} with matching candidate replacement"
        )

    if candidate_replacements:
        if p_start is not None and p_end is not None and base_content is not None:
            if not (0 <= p_start <= p_end <= len(base_content)):
                raise ValueError(
                    f"{p_type} proposal {p_id!r} affected range [{p_start}:{p_end}] out of bounds for base document (length {len(base_content)})"
                )

        expected_contents = []
        expected_hashes = []
        for repl in candidate_replacements:
            if block_insert:
                # Framing is derived only from the stored proposal,
                # after the replacement matches the producing hash.
                from exegesis_engine.patches.patch_service import apply_block_insertion
                framed = apply_block_insertion(base_content, repl, p_start, p_end)
                expected_contents.append(framed)
                expected_hashes.append(hashlib.sha256(framed.encode("utf-8")).hexdigest())
                continue
            expected_contents.append(repl)
            expected_hashes.append(hashlib.sha256(repl.encode("utf-8")).hexdigest())
            if base_content is not None and p_start is not None and p_end is not None:
                patched_from_slice = base_content[:p_start] + repl + base_content[p_end:]
                expected_contents.append(patched_from_slice)
                expected_hashes.append(hashlib.sha256(patched_from_slice.encode("utf-8")).hexdigest())

        matched = False
        if effective_content is not None and effective_content_hash is not None:
            matched = any(effective_content == exp for exp in expected_contents) and any(
                effective_content_hash == exp_h for exp_h in expected_hashes
            )
        elif effective_content is not None:
            matched = any(effective_content == exp for exp in expected_contents)
        elif effective_content_hash is not None:
            matched = any(effective_content_hash == exp_h for exp_h in expected_hashes)
        else:
            matched = False

        if not matched:
            raise ValueError(
                f"persisted content does not match {p_type} output for proposal {p_id!r} "
                f"(base version {p_base_v_id!r}, affected range [{p_start}:{p_end}])"
            )


def verify_other_proposal_output_binding(
    proposal: ProposalFacts,
    run: ProducingRunFacts,
    canonical_run_hash: Any,
    effective_content: str | None,
    effective_content_hash: Any,
) -> None:
    """Any other proposal type: content equals the proposed content (or the
    run's output text) and its digest equals the run's canonical digest."""
    p_id = proposal.proposal_id
    p_proposed_content = proposal.proposed_content
    m_run_id = run.model_run_id
    r_out_text = run.output_text
    expected_content = p_proposed_content if p_proposed_content is not None else r_out_text
    if expected_content is not None and effective_content is not None:
        if effective_content != expected_content:
            raise ValueError(
                f"persisted content does not match proposal {p_id!r} proposed_content"
            )
    if effective_content_hash is not None and effective_content_hash != canonical_run_hash:
        raise ValueError(
            f"persisted content digest/hash {effective_content_hash!r} does not match "
            f"canonical model output digest/hash {canonical_run_hash!r} for model run {m_run_id!r}"
        )
