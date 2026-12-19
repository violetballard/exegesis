"""Card contract import surface and typed action-slot dispatch.

This module defines action-slot and typed ``Selection`` dispatch for cards and
``PatchReviewExecutionOutcome``. The rest of the card contract is defined in
three modules, and every name they define, private ones included, is
re-exported here under the same identity:

- ``capabilities``: ``A2UICapabilities``, the session store and capability
  negotiation and validation.
- ``card_schemas``: card and primitive-block vocabularies, card builders and
  validators.
- ``card_materialization``: engine and Studio card preparation, payload size
  limits, ``UnknownCard`` fallback and canonical proposed-edit actions.

The action contract names imported below stay importable from here as before.
Module-level tables such as ``_ALLOWED_ACTION_SET`` are read in the module that
defines the function using them, so replace such a binding there.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, ClassVar, Literal

from exegesis_shared.contracts.actions import (
    ALLOWED_ACTION_IDS,
    ActionRef,
    PATCH_REVIEW_CLI_COMMAND_ALIASES,
    action_ref_is_valid,
    PolicyGate,
    advance_patch_review_state,
    execute_action_with_policy_gate,
    execute_complete_patch_review_action_with_policy_gate,
    validate_complete_patch_review_capabilities,
    materialize_action_selection_contract,
    materialize_card_actions,
    materialize_cli_fallback_card,
    resolve_complete_patch_review_cli_command_execution,
    resolve_complete_patch_review_control_execution,
    resolve_complete_patch_review_decision_cli_command_execution,
    validate_action_ref,
    validate_patch_review_execution_state,
)
from exegesis_shared.contracts.capabilities import (
    A2UICapabilities,
    A2UISessionStore,
    A2UI_V1_PROTOCOL_VERSION,
    A2UI_VERSION,
    DEMO_CONTEXT_ACTION_IDS,
    DEMO_CONTEXT_CARD_TYPES,
    MINIMUM_V1_CAPABILITIES,
    _ALLOWED_ACTION_SET,
    _coerce_capabilities,
    _validate_capability_names,
    negotiate_capabilities,
    resolve_complete_patch_review_card_cli_command_execution,
    resolve_complete_patch_review_card_control_execution,
    resolve_complete_patch_review_card_decision_cli_command_execution,
    supports_engine_demo_path,
    validate_capabilities,
    validate_complete_patch_review_card_capabilities,
    validate_demo_context_card_capabilities,
    validate_engine_demo_path_capabilities,
)
from exegesis_shared.contracts.card_materialization import (
    _canonical_patch_review_actions,
    _engine_fallback_actions,
    _engine_filter_actions,
    _is_same_patch_review_action,
    _prune_incomplete_unknown_patch_review,
    _studio_filter_actions,
    _unknown_card_safe_actions,
    _unknown_card_support_summary,
    build_unknown_card,
    engine_prepare_card,
    materialize_proposed_edit_card,
    studio_materialize_card,
    validate_card_payload_size,
)
from exegesis_shared.contracts.card_schemas import (
    BASKET_CARD_TYPE,
    COMPACTION_BLOCK_CARD_TYPE,
    CONTEXT_BUDGET_CARD_TYPE,
    CONTEXT_SET_CARD_TYPE,
    GENERIC_CARD_TYPE,
    KNOWN_CARD_TYPES,
    MAX_DISPLAY_COLLECTION_ENTRIES,
    PROPOSED_EDIT_CARD_TYPE,
    RECOVERED_NOTEBOOK_CONTEXT_CARD_TYPE,
    REQUIRED_PRIMITIVE_BLOCKS,
    RETRIEVAL_RESULTS_CARD_TYPE,
    UNKNOWN_CARD_TYPE,
    _ALLOWED_BLOCK_FIELDS,
    _BASKET_CARD_FIELDS,
    _BLOCK_VALIDATORS_BY_TYPE,
    _COMPACTION_BLOCK_CARD_FIELDS,
    _CONTEXT_BUDGET_CARD_FIELDS,
    _CONTEXT_SET_CARD_FIELDS,
    _GENERIC_CARD_FIELDS,
    _PRIMITIVE_BLOCK_REQUIRED_FIELDS,
    _PRIMITIVE_BLOCK_SET,
    _PROPOSED_EDIT_CARD_FIELDS,
    _RECOVERED_NOTEBOOK_CONTEXT_CARD_FIELDS,
    _RETRIEVAL_RESULTS_CARD_FIELDS,
    _UNKNOWN_CARD_FIELDS,
    _VALIDATORS_BY_CARD_TYPE,
    _validate_alert_block,
    _validate_basket_scoped_actions,
    _validate_card_fields,
    _validate_card_identifier,
    _validate_card_title,
    _validate_code_block,
    _validate_context_set_scoped_actions,
    _validate_entry_scoped_actions,
    _validate_item_identifier,
    _validate_item_scoped_actions,
    _validate_item_title,
    _validate_key_value_block,
    _validate_list_block,
    _validate_optional_action_selection,
    _validate_optional_card_actions,
    _validate_optional_card_identifier,
    _validate_progress_block,
    _validate_table_block,
    _validate_typed_mapping,
    _validate_unique_item_ids,
    build_basket_card,
    build_context_set_card,
    build_generic_card,
    build_proposed_edit_card,
    build_retrieval_results_card,
    validate_basket_card,
    validate_bounded_primitive_blocks,
    validate_compaction_block_card,
    validate_context_budget_card,
    validate_context_set_card,
    validate_generic_card,
    validate_known_card,
    validate_primitive_block,
    validate_proposed_edit_card,
    validate_recovered_notebook_context_card,
    validate_retrieval_results_card,
    validate_unknown_card,
)


def materialize_action_slots(card: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    slots: list[dict[str, Any]] = []
    for slot, action in enumerate(materialize_card_actions(card), start=1):
        slots.append(
            {
                "slot": slot,
                "command": str(slot),
                "action": action,
                "aliases": _action_selection_aliases(action),
            }
        )
    return tuple(slots)


def resolve_action_selection(card: dict[str, Any], selection: str | int) -> ActionRef:
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    token = str(selection).strip()
    for slot in materialize_action_slots(card):
        aliases = {slot["command"], *slot["aliases"]}
        if token not in aliases:
            continue
        action = slot["action"]
        return ActionRef(
            id=str(action["id"]),
            label=str(action["label"]),
            payload=dict(action["payload"]),
            confirm=action.get("confirm") if isinstance(action.get("confirm"), dict) else None,
            policy_sensitive=bool(action.get("policy_sensitive", False)),
        )
    raise KeyError(f"Unknown action selection: {selection}")


def resolve_action_from_selection_model(
    card: dict[str, Any],
    selection: Any,
) -> ActionRef:
    """Resolve an ActionRef from a typed Selection model against a card.

    Only ``workflow_card`` selections can drive card action dispatch — any other
    ``Selection.type`` raises ``ValueError`` so callers cannot accidentally route
    inspector or basket selections into the card action path.

    The ``selection.id`` is treated as the action command or alias token and is
    forwarded to ``resolve_action_selection``.  ``KeyError`` is propagated if no
    matching action is found on the card.

    Raises:
        AttributeError: if ``selection`` is not a Selection-like object.
        ValueError: if ``selection.type`` is not ``"workflow_card"``.
        KeyError: if ``selection.id`` does not match any action slot on the card.
    """
    if isinstance(selection, dict):
        sel_type = selection.get("type")
        sel_id = selection.get("id")
    else:
        try:
            sel_type = selection.type
            sel_id = selection.id
        except AttributeError as exc:
            raise AttributeError(
                "selection must be a Selection instance or a dict with 'type' and 'id'"
            ) from exc

    if sel_type != "workflow_card":
        raise ValueError(
            f"Only workflow_card selections can drive card action dispatch; got {sel_type!r}"
        )
    if sel_id is None:
        raise ValueError("Selection is missing 'id'")
    return resolve_action_selection(card, sel_id)


_TYPED_SELECTION_PATCH_ACTION_TO_CONTROL: dict[str, str] = {
    "preview_patch": "preview",
    "apply_patch": "apply",
    "reject_patch": "reject",
}


def _patch_review_control_for_typed_selection(action_ref: ActionRef, entry_point: str) -> str:
    control = _TYPED_SELECTION_PATCH_ACTION_TO_CONTROL.get(action_ref.id)
    if control is None:
        raise ValueError(
            f"Typed Selection resolved to non-patch-review action {action_ref.id!r}; "
            f"{entry_point} requires a "
            "preview_patch, apply_patch, or reject_patch action"
        )
    return control


def execute_patch_review_from_typed_selection_with_policy_gate(
    *,
    card: dict[str, Any],
    selection: Any,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    """Execute a patch review action from a typed Selection model through a policy gate.

    Bridges ``resolve_action_from_selection_model`` (workflow_card guard) directly
    to ``execute_action_with_policy_gate``, closing the typed Selection →
    engine action dispatch loop for the canonical patch review demo path.
    Only ``preview_patch``, ``apply_patch`` and ``reject_patch`` actions are
    dispatched; other card actions go through
    ``execute_card_action_from_typed_selection_with_policy_gate``.

    Raises:
        ValueError: if ``selection.type`` is not ``"workflow_card"``, or if the
            resolved action is not a patch review action (checked before the
            policy gate and executor run).
        KeyError: if ``selection.id`` does not match any action slot on the card.
        PermissionError: if the policy gate denies the action.
    """
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    action_ref = resolve_action_from_selection_model(card, selection)
    _patch_review_control_for_typed_selection(
        action_ref, "execute_patch_review_from_typed_selection_with_policy_gate"
    )
    return execute_action_with_policy_gate(
        action=action_ref,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_card_action_from_typed_selection_with_policy_gate(
    *,
    card: dict[str, Any],
    selection: Any,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
) -> Any:
    """Execute any card action from a typed Selection model through a policy gate.

    Generic companion to ``execute_patch_review_from_typed_selection_with_policy_gate``
    that works for any card type — basket, retrieval, context, or patch review —
    without patch-state advancement.  Callers that need state tracking after a
    patch review decision should use
    ``execute_patch_review_from_typed_selection_and_advance_state`` instead.

    Raises:
        ValueError: if ``selection.type`` is not ``"workflow_card"``.
        KeyError: if ``selection.id`` does not match any action slot on the card.
        PermissionError: if the policy gate denies the action.
    """
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    action_ref = resolve_action_from_selection_model(card, selection)
    return execute_action_with_policy_gate(
        action=action_ref,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


def execute_patch_review_from_typed_selection_and_advance_state(
    *,
    card: dict[str, Any],
    selection: Any,
    capabilities: Any,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: Any = None,
) -> "PatchReviewExecutionOutcome":
    """Execute a patch review action from a typed Selection model and return a typed outcome.

    Combines ``execute_patch_review_from_typed_selection_with_policy_gate`` and
    ``advance_patch_review_state`` into a single authoritative entry point for the
    canonical demo path: typed Selection → policy-gated engine action →
    ``PatchReviewExecutionOutcome`` with updated review state.

    Accepts ``review_state`` as a plain dict, a typed ``PatchReviewState`` object
    (as returned by ``PatchReviewState.from_engine_loop_outcome``), or None so
    that callers on the EngineLoopOutcome → PatchReviewState path do not have to
    call ``.as_dict()`` manually before entering this entry point.

    Callers that only need the executor return value and do not need state
    advancement should use ``execute_patch_review_from_typed_selection_with_policy_gate``
    instead.

    Raises:
        ValueError: if ``selection.type`` is not ``"workflow_card"``, if the
            resolved action is not a patch review action, or if ``review_state``
            is malformed or belongs to a different patch.
        KeyError: if ``selection.id`` does not match any action slot on the card.
        PermissionError: if a decision (apply/reject) is attempted without a
            prior preview, if the patch review is already resolved, or if the
            policy gate denies the action.
        TypeError: if ``review_state`` is not a dict, PatchReviewState, or None.
    """
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    state_dict = _coerce_review_state(review_state)
    action_ref = resolve_action_from_selection_model(card, selection)
    control = _patch_review_control_for_typed_selection(
        action_ref, "execute_patch_review_from_typed_selection_and_advance_state"
    )
    if control in {"apply", "reject"}:
        if state_dict is None:
            raise PermissionError("Patch review decision requires preview")
        validate_patch_review_execution_state(
            control=control,
            patch_id=action_ref.payload.get("patch_id", ""),
            review_state=state_dict,
        )
    executor_result = execute_action_with_policy_gate(
        action=action_ref,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )
    patch_id = str(action_ref.payload.get("patch_id", "")).strip()
    if not patch_id:
        raise ValueError("Patch review action payload must include patch_id")
    new_state = advance_patch_review_state(
        patch_id=patch_id,
        control=control,
        current_state=state_dict,
    )
    return PatchReviewExecutionOutcome(
        executor_result=executor_result,
        review_state=new_state,
        control=control,
        patch_id=patch_id,
    )


def materialize_patch_selection_envelope(card: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    preview_slots = []
    decision_slots = []
    patch_ids: set[str] = set()
    for slot in materialize_action_slots(card):
        action = slot["action"]
        action_id = action.get("id")
        if action_id == "preview_patch":
            preview_slots.append(slot)
        elif action_id in {"apply_patch", "reject_patch"}:
            decision_slots.append(slot)
        else:
            continue
        patch_id = action.get("payload", {}).get("patch_id")
        if isinstance(patch_id, str):
            patch_ids.add(patch_id)
    if not preview_slots and not decision_slots:
        raise ValueError("Patch selection requires preview_patch, apply_patch, or reject_patch actions")
    if len(patch_ids) != 1:
        raise ValueError("Patch selection requires actions for exactly one patch_id")
    return {
        "type": "PatchActionSelection",
        "patch_id": next(iter(patch_ids)),
        "preview": {
            "command": "preview",
            "actions": [slot["command"] for slot in preview_slots],
        },
        "decision": {
            "actions": [slot["command"] for slot in decision_slots],
        },
        "actions": [*preview_slots, *decision_slots],
    }


def execute_patch_review_action(
    *,
    card: dict[str, Any],
    selection: str | int,
    capabilities: A2UICapabilities,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: dict[str, Any] | None = None,
) -> Any:
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    envelope = materialize_patch_selection_envelope(card)
    action = resolve_action_selection(card, selection)
    if action.id not in {"preview_patch", "apply_patch", "reject_patch"}:
        raise ValueError("Patch review selection must resolve to a patch action")
    if action.payload.get("patch_id") != envelope["patch_id"]:
        raise ValueError("Patch review action does not match envelope patch_id")
    control = {
        "preview_patch": "preview",
        "apply_patch": "apply",
        "reject_patch": "reject",
    }[action.id]
    execution = resolve_complete_patch_review_control_execution(
        card,
        patch_id=str(envelope["patch_id"]),
        control=control,
        capabilities=capabilities,
    )
    if control in {"apply", "reject"}:
        if review_state is None:
            raise PermissionError("Patch review decision requires preview")
        validate_patch_review_execution_state(
            control=control,
            patch_id=str(envelope["patch_id"]),
            review_state=review_state,
        )
    action_contract = execution["action_contract"]
    action = ActionRef(
        id=str(action_contract["id"]),
        label=str(action_contract["label"]),
        payload=dict(action_contract["payload"]),
        confirm=action_contract.get("confirm")
        if isinstance(action_contract.get("confirm"), dict)
        else None,
        policy_sensitive=bool(action_contract.get("policy_sensitive", False)),
    )
    return execute_action_with_policy_gate(
        action=action,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
    )


@dataclass(frozen=True)
class PatchReviewExecutionOutcome:
    """Typed result from execute_patch_review_action_and_advance_state.

    ``executor_result`` is whatever the caller's executor returned.
    ``review_state`` is the new patch review state after the control executed.
    ``control`` is the normalized control that was executed: 'preview', 'apply', or 'reject'.
    ``patch_id`` is the patch identifier from the card envelope.
    """

    executor_result: Any
    review_state: dict[str, Any]
    control: str
    patch_id: str

    _VALID_CONTROLS: ClassVar[frozenset[str]] = frozenset({"preview", "apply", "reject"})
    # The typed state last parsed from ``review_state`` and a snapshot of the
    # dict it was parsed from; set per instance by ``typed_review_state``.
    _typed_state_cache: ClassVar[tuple[tuple[Any, ...], Any] | None] = None

    def __post_init__(self) -> None:
        if self.control not in self._VALID_CONTROLS:
            raise ValueError(
                f"PatchReviewExecutionOutcome.control must be one of "
                f"{sorted(self._VALID_CONTROLS)!r}, got {self.control!r}"
            )
        if not isinstance(self.patch_id, str) or not self.patch_id.strip():
            raise ValueError("PatchReviewExecutionOutcome.patch_id must be a non-empty string")
        if self.patch_id != self.patch_id.strip():
            raise ValueError("PatchReviewExecutionOutcome.patch_id must be normalized")
        if not isinstance(self.review_state, dict):
            raise ValueError("PatchReviewExecutionOutcome.review_state must be a dict")

    @property
    def is_resolved(self) -> bool:
        """True when the patch has been given a final decision (apply or reject)."""
        return self.review_state.get("resolved") is True

    @property
    def is_applied(self) -> bool:
        """True when the patch review has resolved as applied."""
        return self.is_resolved and self.resolved_as == "apply"

    @property
    def is_rejected(self) -> bool:
        """True when the patch review has resolved as rejected."""
        return self.is_resolved and self.resolved_as == "reject"

    @property
    def resolved_as(self) -> str | None:
        """The decision control ('apply' or 'reject'), or None if not yet resolved."""
        return self.review_state.get("resolved_as") if self.is_resolved else None

    @property
    def is_previewed(self) -> bool:
        """True when the patch content has been previewed."""
        return self.review_state.get("previewed") is True

    @property
    def is_pending(self) -> bool:
        """True when no control has been executed yet (not previewed and not resolved)."""
        return not self.is_previewed and not self.is_resolved

    @property
    def status(self) -> str:
        """Canonical resolved-status string for this outcome.

        Maps directly to the event-level status: 'previewed', 'applied', or 'rejected'.
        Equivalent to PATCH_REVIEW_RESOLVED_STATUSES[self.control] without requiring
        the caller to import that mapping.
        """
        _status_map = {"preview": "previewed", "apply": "applied", "reject": "rejected"}
        return _status_map[self.control]

    @property
    def typed_review_state(self) -> Any:
        """Typed accessor: return review_state as a PatchReviewState domain object.

        Convenience for engine and future Textual consumers that prefer typed state
        over raw dict access.  Equivalent to PatchReviewState.from_dict(self.review_state).

        The parsed state is cached on the outcome, so the typed shortcuts below
        share one parse.  It is parsed on first use rather than at construction,
        because an outcome may carry a not-yet-valid state (for example ``{}``)
        whose dict accessors still answer.  The cache is reused only while
        ``review_state`` still holds the same keys, value types and values it
        was parsed from, so it never answers for a state the dict no longer
        holds; a malformed state raises on every access, as before.
        """
        from exegesis_shared.models.patch_review_state import PatchReviewState

        snapshot = tuple(
            (key, type(value), value) for key, value in self.review_state.items()
        )
        cached = self._typed_state_cache
        if cached is not None and cached[0] == snapshot:
            return cached[1]
        state = PatchReviewState.from_dict(self.review_state)
        object.__setattr__(self, "_typed_state_cache", (snapshot, state))
        return state

    @property
    def next_controls(self) -> tuple[str, ...]:
        """Controls the engine loop may offer next, derived from the post-action state.

        Shortcut for ``outcome.typed_review_state.available_controls()``.  Returns
        ``("apply", "reject")`` after a successful preview, ``()`` after a decision,
        and ``("preview",)`` if the outcome left the patch in a pending state (unusual
        but possible in error-recovery paths).
        """
        return self.typed_review_state.available_controls()

    def can_advance(self, control: str) -> bool:
        """Return True if the post-action state can be transitioned using *control*.

        Accepts: "preview", "apply", "reject", or matching action IDs:
        "preview_patch", "apply_patch", "reject_patch".
        Returns False for unknown or invalid controls rather than raising.
        Shortcut for ``outcome.typed_review_state.can_advance(control)``.
        """
        return self.typed_review_state.can_advance(control)

    def resolved_control(self) -> str | None:
        """The decision control ('apply' or 'reject'), or None if not yet resolved.

        Shortcut for ``outcome.typed_review_state.resolved_control()``.
        """
        return self.typed_review_state.resolved_control()

    def available_action_ids(self) -> tuple[str, ...]:
        """Return action IDs corresponding to available_controls(), in canonical order.

        Shortcut for ``outcome.typed_review_state.available_action_ids()``.
        """
        return self.typed_review_state.available_action_ids()

    @property
    def patch_outcome(self) -> Literal["previewed", "applied", "rejected"] | None:
        """Return the patch outcome status corresponding to this state.

        Shortcut for ``outcome.typed_review_state.patch_outcome``.
        """
        return self.typed_review_state.patch_outcome

    @property
    def engine_status(self) -> Literal["pending", "waiting_for_action", "complete"]:
        """Return the engine-vocabulary status string for this state.

        Shortcut for ``outcome.typed_review_state.engine_status``.
        """
        return self.typed_review_state.engine_status

    def next_action_hints(self) -> list[dict[str, Any]]:
        """Return structured next-action hints for this state, in canonical order.

        Shortcut for ``outcome.typed_review_state.next_action_hints()``.
        """
        return self.typed_review_state.next_action_hints()

    def as_contract(self) -> dict[str, Any]:
        """Serialize to a stable contract dict for engine-loop logging and event payloads.

        Keys: ``patch_id``, ``control``, ``status``, ``is_resolved``, ``is_previewed``,
        ``resolved_as``, ``next_controls``, ``review_state``.
        """
        return {
            "patch_id": self.patch_id,
            "control": self.control,
            "status": self.status,
            "is_resolved": self.is_resolved,
            "is_previewed": self.is_previewed,
            "resolved_as": self.resolved_as,
            "next_controls": list(self.next_controls),
            "review_state": dict(self.review_state),
        }

    @classmethod
    def from_contract(
        cls,
        contract: dict[str, Any],
        *,
        executor_result: Any = None,
    ) -> "PatchReviewExecutionOutcome":
        """Reconstruct from a contract dict produced by ``as_contract()``.

        ``executor_result`` defaults to ``None`` because it is not serialized into
        the contract (it is caller-owned).  Pass it explicitly when the original
        result is still in scope.

        Raises ``ValueError`` if the contract is malformed or missing required keys.
        """
        if not isinstance(contract, dict):
            raise ValueError("PatchReviewExecutionOutcome contract must be a dict")
        unexpected_keys = set(contract) - {
            "patch_id",
            "control",
            "status",
            "is_resolved",
            "is_previewed",
            "resolved_as",
            "next_controls",
            "review_state",
        }
        if unexpected_keys:
            field_list = ", ".join(sorted(unexpected_keys))
            raise ValueError(f"Unsupported PatchReviewExecutionOutcome field(s): {field_list}")
        patch_id = contract.get("patch_id")
        if not isinstance(patch_id, str) or not patch_id.strip():
            raise ValueError("PatchReviewExecutionOutcome contract patch_id is required")
        control = contract.get("control")
        if control not in cls._VALID_CONTROLS:
            raise ValueError(
                f"PatchReviewExecutionOutcome contract control must be one of "
                f"{sorted(cls._VALID_CONTROLS)!r}, got {control!r}"
            )
        review_state = contract.get("review_state")
        if not isinstance(review_state, dict):
            raise ValueError("PatchReviewExecutionOutcome contract review_state must be a dict")
        return cls(
            executor_result=executor_result,
            review_state=dict(review_state),
            control=str(control),
            patch_id=patch_id,
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the dictionary representation of this outcome."""
        return self.as_contract()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PatchReviewExecutionOutcome:
        """Construct a PatchReviewExecutionOutcome from a dictionary representation."""
        return cls.from_contract(data)


def execute_patch_review_action_and_advance_state(
    *,
    card: dict[str, Any],
    selection: str | int,
    capabilities: A2UICapabilities,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: Any = None,
) -> PatchReviewExecutionOutcome:
    """Execute a patch review action and return a typed PatchReviewExecutionOutcome.

    Wraps execute_patch_review_action and advance_patch_review_state into a single
    authoritative call for the engine demo path, so callers don't need to advance
    state separately after a successful execution.
    """
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    envelope = materialize_patch_selection_envelope(card)
    patch_id = str(envelope["patch_id"])
    action_obj = resolve_action_selection(card, selection)
    control = {
        "preview_patch": "preview",
        "apply_patch": "apply",
        "reject_patch": "reject",
    }.get(action_obj.id)
    if control is None:
        raise ValueError("Patch review selection must resolve to a patch action")
    state_dict = _coerce_review_state(review_state)
    result = execute_patch_review_action(
        card=card,
        selection=selection,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
        review_state=state_dict,
    )
    new_state = advance_patch_review_state(
        patch_id=patch_id,
        control=control,
        current_state=state_dict,
    )
    return PatchReviewExecutionOutcome(
        executor_result=result,
        review_state=new_state,
        control=control,
        patch_id=patch_id,
    )


def _coerce_review_state(review_state: Any) -> dict[str, Any] | None:
    """Normalize review_state to a plain dict (or None) accepted by actions layer.

    Accepts a typed PatchReviewState dataclass, a plain dict, or None so that
    callers who hold a PatchReviewState object from from_engine_loop_outcome() do
    not have to call .as_dict() manually before entering the execute-and-advance path.
    """
    if review_state is None:
        return None
    if isinstance(review_state, dict):
        return review_state
    # Accept PatchReviewState without importing it at module level (avoids circular deps).
    as_dict = getattr(review_state, "as_dict", None)
    if callable(as_dict):
        return as_dict()
    raise TypeError(
        f"review_state must be a dict, PatchReviewState, or None; got {type(review_state).__name__!r}"
    )


def execute_complete_patch_review_action_and_advance_state(
    *,
    card: dict[str, Any],
    patch_id: str,
    control: str,
    capabilities: A2UICapabilities,
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: Any = None,
) -> PatchReviewExecutionOutcome:
    """Execute a complete-patch-review action and return a typed PatchReviewExecutionOutcome.

    Validates complete-patch-review capabilities, executes the action through the
    policy gate, and advances the review state in one authoritative call.  Use this
    as the engine demo-path entry point when the card carries a full
    ``complete_patch_review_actions`` contract.
    """
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    expected_patch_id = patch_id.strip()
    if not expected_patch_id:
        raise ValueError("patch_id is required")
    normalized_control = control.strip().lower()
    state_dict = _coerce_review_state(review_state)
    result = execute_complete_patch_review_action_with_policy_gate(
        card=card,
        patch_id=expected_patch_id,
        control=normalized_control,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
        review_state=state_dict,
    )
    new_state = advance_patch_review_state(
        patch_id=expected_patch_id,
        control=normalized_control,
        current_state=state_dict,
    )
    return PatchReviewExecutionOutcome(
        executor_result=result,
        review_state=new_state,
        control=normalized_control,
        patch_id=expected_patch_id,
    )


def execute_complete_patch_review_cli_command_and_advance_state(
    *,
    card: dict[str, Any],
    patch_id: str,
    command: str,
    capabilities: "A2UICapabilities",
    policy_gate: PolicyGate,
    executor: Callable[[ActionRef], Any],
    review_state: Any = None,
) -> PatchReviewExecutionOutcome:
    """Execute a complete-patch-review CLI command and return a typed PatchReviewExecutionOutcome.

    CLI companion to ``execute_complete_patch_review_action_and_advance_state``.
    Accepts human-readable command strings ('preview', 'apply', 'reject', 'apply_patch', etc.)
    and routes them through the complete-patch-review capability contract before
    executing and advancing the review state in one authoritative call.

    This closes the CLI fallback surface for the canonical demo path: callers can
    track state across preview → apply/reject without calling advance_patch_review_state
    separately.

    Raises:
        ValueError: if ``patch_id`` is empty or the command does not map to a valid control.
        PermissionError: if the policy gate denies the action or a decision is attempted
            without a prior preview.
    """
    if not isinstance(card, dict):
        raise ValueError("Card must be a dictionary")
    execution = resolve_complete_patch_review_cli_command_execution(
        card,
        patch_id=patch_id,
        command=command,
        capabilities=capabilities,
    )
    control = str(execution["control"])
    return execute_complete_patch_review_action_and_advance_state(
        card=card,
        patch_id=patch_id,
        control=control,
        capabilities=capabilities,
        policy_gate=policy_gate,
        executor=executor,
        review_state=review_state,
    )


def _action_selection_aliases(action: dict[str, Any]) -> tuple[str, ...]:
    action_id = str(action.get("id", ""))
    aliases = [action_id]
    for control, control_aliases in PATCH_REVIEW_CLI_COMMAND_ALIASES.items():
        expected_action_id = "preview_patch" if control == "preview" else f"{control}_patch"
        if action_id == expected_action_id:
            aliases.extend(alias for alias in control_aliases if alias not in aliases)
    return tuple(aliases)
