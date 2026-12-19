"""The application service's key lists, action tables and small helpers.

None of these needs the service: the service class reads the tables and calls
the helpers from its methods, so they import without it.
"""
from __future__ import annotations

import functools
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, TypeGuard

from exegesis_engine.api.patch_results import PatchDecision
from exegesis_engine.state.models import BasketItem
from exegesis_engine.workflow.metadata_keys import _CALLER_INSTRUCTION_TEXT_KEYS
from exegesis_shared.utils.document_names import DOCUMENT_CATEGORY_FOLDERS


_SEGMENT_LINEAGE_KEYS = (
    "origin_actor_kind",
    "actor_kind",
    "author_principal_id",
    "device_instance_id",
    "model_run_id",
    "instruction_message_id",
    "session_id",
    "instruction_hash",
    "source_version_id",
    "proposal_id",
    "lineage",
)

_MODEL_ONLY_SEGMENT_LINEAGE_KEYS = frozenset(
    {
        "model_run_id",
        "instruction_message_id",
        "instruction_hash",
    }
)
_ACTOR_KIND_LINEAGE_KEYS = frozenset({"origin_actor_kind", "actor_kind"})
# A model-origin mutation must name its producing model on its own durable
# record.  ``_SEGMENT_LINEAGE_KEYS`` only carries the run link, which leaves the
# committed event dependent on adjacent rows to answer "which model wrote this".
_MODEL_ORIGIN_ATTRIBUTION_KEYS = (
    "producing_model_id",
    "producing_provider",
    "producing_runtime",
)


def _require_text_argument(
    value: object,
    name: str,
    *,
    optional: bool = False,
    allow_blank: bool = False,
    type_message: str | None = None,
) -> None:
    """Refuse a public string argument that is not text, is blank or holds NUL.

    ``optional`` admits None; ``allow_blank`` skips the blank test for text
    whose empty value is meaningful. The messages are pinned by tests, so each
    one is built from ``name`` exactly as the inline checks wrote it.
    """
    if value is None and optional:
        return
    if not isinstance(value, str):
        raise TypeError(type_message or f"{name} must be a string")
    if not allow_blank and not value.strip():
        raise ValueError(f"{name} cannot be empty or whitespace only")
    if "\x00" in value:
        raise ValueError(f"{name} cannot contain null bytes")


def _validate_basket_item_arguments(
    item_id: object, item_type: object, label: object, payload: object
) -> None:
    _require_text_argument(item_id, "item_id")
    _require_text_argument(item_type, "item_type")
    _require_text_argument(label, "label", optional=True, type_message="label must be a string or None")
    if payload is not None and not isinstance(payload, dict):
        raise TypeError("payload must be a dictionary or None")


def _is_revision_target_range(value: object) -> TypeGuard[tuple[int, int] | list[int]]:
    """Recognize a saved revision's two integer offsets before checking document bounds."""
    return (
        isinstance(value, (tuple, list))
        and len(value) == 2
        and all(isinstance(bound, int) and not isinstance(bound, bool) for bound in value)
    )


# Basket item types refused at admission under 'standard' when the item is a
# transcript, with the refusal each one gives. The texts are the client's, which
# refuses the same two kinds of item before they reach the engine.
_STANDARD_TRANSCRIPT_ADMISSION_REFUSALS = {
    "excerpt": (
        "Transcript excerpts require a confidential local model. "
        "Anonymize and save them in a memo or summary first."
    ),
    "document": (
        "Transcripts and transcript excerpts require a confidential local model. "
        "Anonymize and save excerpts in a memo or summary first."
    ),
}


# Displayable instruction recorded for a model dispatch that carries no caller
# instruction and no seed text of its own.  The action itself is then the whole
# instruction, and a canonical instruction message must still exist before the
# adapter runs.
_CANONICAL_ACTION_INSTRUCTIONS = {
    "draft_from_basket": "Draft from basket",
    "revise_selection": "Revise selection",
    "revise_from_basket": "Revise selection from basket",
}

# A generated draft's metadata may also hold the text under the name its
# generation record uses. Its proposal names the instruction by id and drops
# all three.
_GENERATED_DRAFT_INSTRUCTION_TEXT_KEYS: tuple[str, ...] = (
    *_CALLER_INSTRUCTION_TEXT_KEYS,
    "instruction_text",
)


def _caller_instruction_text(
    instruction: object,
    prompt: object,
    metadata: object,
) -> object:
    """Return the first instruction text a caller gave, or ``None``.

    The explicit ``instruction`` and ``prompt`` arguments come before the
    metadata keys in ``_CALLER_INSTRUCTION_TEXT_KEYS``. The first value that
    is set is returned as given; callers check its type and strip it.
    """
    candidates: list[object] = [instruction, prompt]
    if isinstance(metadata, dict):
        candidates.extend(metadata.get(key) for key in _CALLER_INSTRUCTION_TEXT_KEYS)
    for candidate in candidates:
        if candidate:
            return candidate
    return None

# How a provenance record's keys are copied into the version link an action
# reports: each record key, and the link keys that receive its value.
_VERSION_LINK_COPIED_KEYS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("patch_id", ("patch_id",)),
    ("resulting_version_id", ("resulting_version_id", "version_id")),
    ("instruction_message_id", ("instruction_message_id",)),
    ("source_run_id", ("source_run_id", "run_id")),
    ("target_range", ("target_range",)),
    ("affected_segments", ("affected_segments",)),
    ("decision", ("decision", "outcome")),
    ("initiator", ("initiator",)),
    ("decision_maker", ("decision_maker",)),
    ("actor", ("actor",)),
    ("producing_model_id", ("producing_model_id",)),
    ("card_id", ("card_id",)),
    ("trash_id", ("trash_id",)),
    ("pre_document_hash", ("pre_document_hash",)),
    ("post_document_hash", ("post_document_hash",)),
)

# What the version link names, from the first of these record keys present.
_VERSION_LINK_TARGET_KEYS: tuple[tuple[str, str], ...] = (
    ("target_document_id", "document_id"),
    ("continuation_document_id", "document_id"),
    ("doc_id", "document_id"),
    ("output_card_id", "card_id"),
)

# The public wrappers can change an in-memory basket without a project or executor.
_EXECUTOR_OPTIONAL_ACTIONS: frozenset[str] = frozenset(
    {"add_basket_item", "remove_basket_item", "clear_basket"}
)

@dataclass(frozen=True)
class _PatchDecisionAction:
    fixed_decision: PatchDecision | None = None
    check_preview_freshness: bool = True
    allow_saved_target: bool = False
    require_named_confirmation: bool = False
    require_named_confirmation_for_rejection: bool = False


# Both the wrapper and the executor enforce this policy. Accepting a saved
# target needs a named confirmation, and resolve_patch checks freshness inside
# its audited failure boundary.
_PATCH_DECISION_ACTIONS = MappingProxyType({
    "apply_patch": _PatchDecisionAction(fixed_decision="accepted", allow_saved_target=True),
    "reject_patch": _PatchDecisionAction(fixed_decision="rejected", require_named_confirmation=True),
    "resolve_patch": _PatchDecisionAction(
        check_preview_freshness=False, allow_saved_target=True, require_named_confirmation_for_rejection=True,
    ),
    "resolve_patch_and_save_session": _PatchDecisionAction(require_named_confirmation=True),
})

# The actions a patch card offers, in the order the card lists them.
_PATCH_CARD_ACTIONS = (
    ("preview_patch", "Preview"),
    ("apply_patch", "Apply"),
    ("reject_patch", "Reject"),
)


def _patch_card_actions(patch_id: str, *, include_preview: bool) -> list[dict[str, object]]:
    """Return the actions of a patch card, each naming the patch.

    A revision's card offers a preview first. A registered draft's card
    offers only apply and reject, because registering the draft previews it.
    """
    return [
        {"id": action_id, "label": label, "payload": {"patch_id": patch_id}}
        for action_id, label in _PATCH_CARD_ACTIONS
        if include_preview or action_id != "preview_patch"
    ]


def _instruction_link_origin(link: dict[str, object]) -> str:
    """Classify an immutable instruction link by the event that recorded it."""
    return (
        "notebook"
        if link["event_type"] == "instruction_message.linked"
        else "app_action"
    )


# The document categories of this build. A category's folder is the first
# segment of the label of every document in it; its document type is what a
# document created in it is called. The tables are shared with the client
# through exegesis_shared.utils.document_names; everything below derives from
# them.
_DOCUMENT_CATEGORY_DIRS = DOCUMENT_CATEGORY_FOLDERS


@dataclass(frozen=True)
class _BasketCardRequest:
    """What plan_from_basket and draft_from_basket settle before making a card.

    ``action_run_id`` is also the card's source run until the card or a
    persisted model run names another. ``card_metadata`` is the metadata
    handed to the service that makes the card; the action adds its
    instruction reference to it before that.
    """

    context_items: list[BasketItem]
    context_snippets: dict[str, list[str]]
    action_run_id: str
    intended_target: str
    caller_run_id: str | None
    card_metadata: dict[str, object]


def _patch_preview_diffs_shared_per_call(method: Callable[..., Any]) -> Callable[..., Any]:
    """Let one call compute each patch's preview diff once.

    A patch decision writes the preview diff into several records, and each one
    asked for it again. Inside the wrapped call the first diff of a patch is
    reused for the same patch object. Nothing is kept once the outermost
    wrapped call returns, so no diff outlives the decision.
    """

    @functools.wraps(method)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        previous = self._patch_preview_diff_memo
        self._patch_preview_diff_memo = {} if previous is None else previous
        try:
            return method(self, *args, **kwargs)
        finally:
            self._patch_preview_diff_memo = previous

    return wrapper


class _ContextDictAttribute:
    """A service attribute held in a per-service context variable as a dictionary.

    The value is read from, and written to, the instance's context variable
    named after the attribute plus ``_var``. A read returns a copy, so a caller
    cannot change the stored value in place, and ``None`` stores an empty one.
    """

    def __set_name__(self, owner: type, name: str) -> None:
        self._var_attr = f"{name}_var"

    def __get__(self, obj: Any, objtype: type | None = None) -> Any:
        if obj is None:
            return self
        value = getattr(obj, self._var_attr).get()
        return dict(value) if value else {}

    def __set__(self, obj: Any, val: dict[str, Any] | None) -> None:
        getattr(obj, self._var_attr).set({} if val is None else dict(val))
