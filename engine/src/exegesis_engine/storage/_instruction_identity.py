"""Instruction identity rules for the trust store.

An instruction has three representations, and they are compared with
different equality rules:

* the **canonical message row** in the encrypted ``instruction_messages``
  table, which keeps the raw instruction id, session id, version text, hash,
  origin, action id and the active/tombstoned status;
* the **history link** in the redacted ``audit_provenance`` stream
  (``instruction_message.linked`` or ``action_instruction.created``), whose
  id, session, version and action id may be redaction envelopes rather than
  raw values; and
* the **model-request binding** row, which copies the canonical message's raw
  session, version, hash and origin at dispatch time.

Resolution therefore returns separate facts rather than one merged record:
:class:`InstructionMessageResolution` (which canonical row an id resolved to,
and its disposition) and :class:`InstructionLinkResolution` (which history
links an id resolved to, still in their redacted form).  A caller decides
for itself whether a ``historical`` (tombstoned or legacy placeholder)
instruction is acceptable: readers return it, dispatch refuses it.

Alias precedence is exact first.  An AppAction instruction has a canonical id
(``app-action-instruction-*``) and a display id (``inst-app-action-*``);
:func:`instruction_alias_candidates` tries the requested id, then its
canonical alias, then its display alias, and the first candidate that has a
record wins.  An exact record always shadows an alias.

Equality rules:

* binding vs canonical row (:func:`binding_conflicts_with_message`): plain
  equality of the raw values, because both are raw.
* history link vs canonical row (:func:`link_conflict_with_message`): session
  and version compare at the redacted audit representation through the
  store's matchers, the hash compares exactly, and the origin is derived
  from the link's event type. AppAction links compare action ids using the
  action field's audit representation.
* stored model-run claims vs canonical row and history link
  (:func:`run_claim_conflict_with_message`,
  :func:`run_claim_conflict_with_link`): a run's session and instruction
  hash compare raw against the row and, for the session, at the redacted
  representation against the link; a missing value on either side is not
  compared.  Each caller keeps its own refusal messages and order.

Everything here is pure: no database, filesystem, environment or lock
access.  :mod:`exegesis_engine.storage.sqlite_store` keeps the SQL, the
redaction-boundary matchers, the transaction and every refusal it raises.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping


NOTEBOOK_LINK_EVENT = "instruction_message.linked"
APP_ACTION_LINK_EVENT = "action_instruction.created"

DISPOSITION_MISSING = "missing"
DISPOSITION_ACTIVE = "active"
DISPOSITION_HISTORICAL = "historical"


def canonical_model_instruction_id(instruction_message_id: str) -> str:
    display_prefix = "inst-app-action-"
    canonical_prefix = "app-action-instruction-"
    if instruction_message_id.startswith(display_prefix):
        return canonical_prefix + instruction_message_id[len(display_prefix):]
    return instruction_message_id


def display_model_instruction_id(instruction_message_id: str) -> str:
    canonical_prefix = "app-action-instruction-"
    display_prefix = "inst-app-action-"
    if instruction_message_id.startswith(canonical_prefix):
        return display_prefix + instruction_message_id[len(canonical_prefix):]
    return instruction_message_id


def instruction_alias_candidates(instruction_message_id: str) -> tuple[str, ...]:
    """Return the ids to try for ``instruction_message_id``, exact first.

    The canonical alias is tried before the display alias, and an alias is
    listed only when it differs from the requested id.
    """
    candidates = [instruction_message_id]
    canonical_id = canonical_model_instruction_id(instruction_message_id)
    if canonical_id != instruction_message_id:
        candidates.append(canonical_id)
    display_id = display_model_instruction_id(instruction_message_id)
    if display_id != instruction_message_id:
        candidates.append(display_id)
    return tuple(candidates)


def instruction_lookup_candidates(
    instruction_message_id: Any,
    *,
    aliases: bool,
) -> tuple[Any, ...]:
    """Return the ids a resolver tries: exact only, or exact first then aliases.

    Exact-only lookup is for an id a model run already stored; writers
    resolved that id through its aliases when they recorded it.
    """
    if not aliases:
        return (instruction_message_id,)
    return instruction_alias_candidates(instruction_message_id)


def same_instruction_up_to_alias(left: str, right: str) -> bool:
    """Whether two ids name one instruction once display ids are canonical.

    This is the claim rule for a proposal or accepted version that names a
    run's instruction: the display alias of a stored canonical id is the same
    instruction, any other difference is not.
    """
    return canonical_model_instruction_id(left) == canonical_model_instruction_id(right)


def link_event_origin(event_type: Any) -> str:
    """Return the canonical message origin a history-link event type implies."""
    return "notebook" if event_type == NOTEBOOK_LINK_EVENT else "app_action"


@dataclass(frozen=True)
class InstructionMessageResolution:
    """Which canonical message row an instruction id resolved to.

    ``resolved_id`` is the candidate that matched, or the requested id when
    nothing matched.  ``message`` is the decoded row the store returns to its
    callers unchanged.
    """

    requested_id: str
    resolved_id: str
    message: dict[str, Any] | None

    @property
    def disposition(self) -> str:
        """``missing``, ``active``, or ``historical`` (tombstoned/placeholder)."""
        if self.message is None:
            return DISPOSITION_MISSING
        if self.message.get("status") == "active":
            return DISPOSITION_ACTIVE
        return DISPOSITION_HISTORICAL


@dataclass(frozen=True)
class InstructionLinkResolution:
    """Which redacted history links an instruction id resolved to.

    ``links`` are the decoded link records of the first candidate that has
    any, in stream order; they are not merged or checked for conflicts here.
    ``resolved_id`` is that candidate, or the requested id when no candidate
    has links.
    """

    requested_id: str
    resolved_id: str
    links: tuple[dict[str, Any], ...]


def link_conflict_with_message(
    message: Mapping[str, Any],
    link: Mapping[str, Any],
    *,
    session_matches: Callable[[Any, Any], bool],
    version_matches: Callable[[Any, Any], bool],
    action_matches: Callable[[Any, Any], bool],
) -> str | None:
    """Return the refusal when a canonical row disagrees with its history link."""
    expected_origin = link_event_origin(link["event_type"])
    if (
        not session_matches(link["session_id"], message["session_id"])
        or not version_matches(link["message_version"], message["message_version"])
        or message["message_hash"] != link["message_hash"]
        or message["origin"] != expected_origin
    ):
        return "canonical instruction message conflicts with its immutable history link"
    if expected_origin == "app_action" and not action_matches(link["action_id"], message["action_id"]):
        return "canonical AppAction instruction conflicts with its history link"
    return None


def binding_conflicts_with_message(
    binding: Mapping[str, Any],
    message: Mapping[str, Any],
) -> bool:
    """Whether a model-request binding no longer matches its canonical row."""
    return (
        binding["instruction_session_id"] != message["session_id"]
        or binding["instruction_message_version"] != message["message_version"]
        or binding["instruction_message_hash"] != message["message_hash"]
        or binding["instruction_origin"] != message["origin"]
    )


RUN_CLAIM_SESSION = "session_id"
RUN_CLAIM_INSTRUCTION_HASH = "instruction_hash"


def run_claim_conflict_with_message(
    run_session_id: Any,
    run_instruction_hash: Any,
    message: Mapping[str, Any],
) -> str | None:
    """Return which stored-run claim disagrees with the canonical row, if any.

    Both sides are raw, so the comparison is plain equality.  A missing
    (empty) value on either side is not compared.  The session is checked
    before the hash; the result is :data:`RUN_CLAIM_SESSION`,
    :data:`RUN_CLAIM_INSTRUCTION_HASH` or ``None``.
    """
    message_session = message.get("session_id")
    if run_session_id and message_session and run_session_id != message_session:
        return RUN_CLAIM_SESSION
    message_hash = message.get("message_hash")
    if run_instruction_hash and message_hash and run_instruction_hash != message_hash:
        return RUN_CLAIM_INSTRUCTION_HASH
    return None


def run_claim_conflict_with_link(
    run_session_id: Any,
    run_instruction_hash: Any,
    link: Mapping[str, Any],
    *,
    session_matches: Callable[[Any, Any], bool],
) -> str | None:
    """Return which stored-run claim disagrees with the history link, if any.

    The link's session may be a redaction envelope, so it is compared through
    the store's redacted-session matcher; the hash compares exactly.  Missing
    values are not compared and the session is checked first, as for
    :func:`run_claim_conflict_with_message`.
    """
    link_session = link.get("session_id")
    if run_session_id and link_session and not session_matches(link_session, run_session_id):
        return RUN_CLAIM_SESSION
    link_hash = link.get("message_hash")
    if run_instruction_hash and link_hash and run_instruction_hash != link_hash:
        return RUN_CLAIM_INSTRUCTION_HASH
    return None
