"""Metadata rules shared by the plan, draft and revision services.

Each service builds a card's or a patch's metadata from the caller's
metadata and the engine's own statements about the run. The rules for that
preamble, and the list of keys only the engine may state, live here once so
that the services cannot drift apart.
"""
from __future__ import annotations

import uuid

from exegesis_engine.audit.payload_sanitizer import (
    is_sensitive_key,
    sanitize_untrusted_identifier,
    sanitize_with_redactions,
)
from exegesis_engine.state.models import BasketItem
from exegesis_engine.workflow.metadata_keys import MODEL_STATE_METADATA_KEYS


# The engine-set model-state fields every card or patch carries, whether or
# not a model was dispatched.
ALWAYS_STATED_MODEL_STATE_KEYS = frozenset({"generation_mode", "model_dispatched", "model_outcome"})

_RAW_INSTRUCTION_KEYS = ("instruction", "prompt", "raw_instruction", "raw_prompt")


def validate_context_snippets(snippets: object, *, allow_envelopes: bool = False) -> None:
    """Check the shape of a snippets mapping.

    Only snippets that arrive inside caller metadata, which may already have
    been sanitized, are allowed to hold redaction envelopes; the draft and
    revision services drop those before dispatch. A snippets argument must
    be text.
    """
    if snippets is not None:
        if not isinstance(snippets, dict):
            raise TypeError("context_snippets must be a dictionary")
        for k, v in snippets.items():
            if not isinstance(k, str):
                raise TypeError("context_snippets keys must be strings")
            if "\x00" in k:
                raise ValueError("context_snippets keys cannot contain null bytes")
            if not isinstance(v, list):
                raise TypeError("context_snippets values must be lists")
            for snippet in v:
                if allow_envelopes and isinstance(snippet, dict) and "value_fingerprint" in snippet:
                    continue
                if not isinstance(snippet, str):
                    raise TypeError("context_snippets list elements must be strings")
                if "\x00" in snippet:
                    raise ValueError("context_snippets list elements cannot contain null bytes")


def validate_basket_arguments(
    basket_items: object,
    *,
    prompt: object,
    instruction: object,
    context_snippets: object,
    prior_context_summary: object,
) -> None:
    """Check the arguments a plan or draft card is built from, except its metadata.

    The checks run in this order so that a call with several bad arguments
    is refused for the same one by either service.
    """
    if not isinstance(basket_items, list):
        raise TypeError("basket_items must be a list")
    for item in basket_items:
        if not isinstance(item, BasketItem):
            raise TypeError("basket_items must contain only BasketItem instances")

    if prompt is not None and not isinstance(prompt, str):
        raise TypeError("prompt must be a string")
    if instruction is not None and not isinstance(instruction, str):
        raise TypeError("instruction must be a string")

    validate_context_snippets(context_snippets)
    if prior_context_summary is not None and not isinstance(prior_context_summary, str):
        raise TypeError("prior_context_summary must be a string")


def validate_caller_metadata(metadata: object) -> None:
    """Check that caller metadata, when given, is a mapping with string keys."""
    if metadata is not None:
        if not isinstance(metadata, dict):
            raise TypeError("metadata must be a dictionary")
        for key in metadata:
            if not isinstance(key, str):
                raise TypeError("metadata keys must be string types")


def caller_metadata(
    metadata: dict[str, object] | None,
    *,
    excluded_keys: frozenset[str] = frozenset(),
) -> dict[str, object]:
    """The caller's metadata as a card or patch may carry it.

    Model state, ``excluded_keys`` and sensitive keys are dropped, every
    value is sanitized, the raw instruction is never copied, and the
    initiator is reduced to a principal identifier.
    """
    meta: dict[str, object] = {}
    if metadata is not None:
        clean_metadata = {
            k: v for k, v in metadata.items()
            if k not in MODEL_STATE_METADATA_KEYS
            and k not in excluded_keys
            and not is_sensitive_key(str(k))
        }
        sanitized_clean, _ = sanitize_with_redactions(clean_metadata)
        if isinstance(sanitized_clean, dict):
            meta.update(sanitized_clean)

    for key in _RAW_INSTRUCTION_KEYS:
        meta.pop(key, None)

    raw_initiator = (metadata or {}).get("initiator")
    if raw_initiator is not None and str(raw_initiator).strip():
        meta["initiator"] = sanitize_untrusted_identifier(str(raw_initiator).strip(), prefix="principal")
    return meta


# Card fields the engine derives from the basket itself. A caller's metadata
# never replaces them.
_ENGINE_BASKET_CARD_KEYS = frozenset({"item_count", "snippet_count", "basket_item_ids"})


def basket_card_metadata(
    basket_items: list[BasketItem],
    context_snippets: dict[str, list[str]] | None,
    metadata: dict[str, object] | None,
    *,
    excluded_keys: frozenset[str],
) -> dict[str, object]:
    """Return a basket card's metadata before its run and target fields.

    The engine's basket fields are computed here and win over the caller's:
    the counts and ids describe the basket that was passed, and only snippets
    of items in that basket are counted. The caller's remaining keys, less
    ``excluded_keys``, are kept as ``caller_metadata`` gives them.
    """
    basket_item_ids = [item.id for item in basket_items]
    in_basket = set(basket_item_ids)
    engine_fields: dict[str, object] = {
        "item_count": len(basket_items),
        "snippet_count": sum(
            len(snippets)
            for item_id, snippets in (context_snippets or {}).items()
            if item_id in in_basket
        ),
    }
    if basket_item_ids:
        engine_fields["basket_item_ids"] = basket_item_ids
    sanitized_engine, _ = sanitize_with_redactions(engine_fields)
    card_metadata: dict[str, object] = dict(sanitized_engine)
    card_metadata.update(
        caller_metadata(metadata, excluded_keys=excluded_keys | _ENGINE_BASKET_CARD_KEYS)
    )
    return card_metadata

def resolve_run_ids(meta: dict[str, object], kind: str) -> tuple[str, str]:
    """The action and source run ids for a card or patch, as (action, source).

    The caller's own ids are kept when they are valid identifiers; a missing
    source run is minted as ``run-<kind>-<uuid>`` and a missing action run
    is the source run.
    """
    action_run_id = sanitize_untrusted_identifier(meta.get("action_run_id"), prefix="run")
    source_run_id = sanitize_untrusted_identifier(meta.get("source_run_id"), prefix="run")
    if source_run_id is None:
        source_run_id = sanitize_untrusted_identifier(meta.get("run_id"), prefix="run")
    if source_run_id is None:
        source_run_id = f"run-{kind}-{uuid.uuid4()}"
    if action_run_id is None:
        action_run_id = source_run_id
    return action_run_id, source_run_id


def raw_intended_target(meta: dict[str, object]) -> object:
    """The first target the metadata names, before sanitizing."""
    return (
        meta.get("intended_target")
        or meta.get("target_document_id")
        or meta.get("target_doc_id")
        or meta.get("target_document")
        or meta.get("target_path")
    )


def basket_outline(
    basket_items: list[BasketItem],
    context_snippets: dict[str, list[str]] | None,
    prior_context_summary: str | None,
    *,
    empty_text: str,
    bare_item_line: str,
) -> str:
    """The deterministic body of a plan or draft card.

    ``bare_item_line`` is formatted with ``label`` and ``item_type`` for an
    item that has no snippet.
    """
    if not basket_items:
        return empty_text
    lines = []
    if prior_context_summary:
        lines.append(f"Prior session context:\n{prior_context_summary}\n")
    for item in basket_items:
        snippets = (context_snippets or {}).get(item.id, [])
        if snippets:
            for idx, snippet in enumerate(snippets):
                excerpt = snippet[:200].strip()
                if len(snippets) > 1:
                    lines.append(f"- {item.label} ({item.item_type}) [{idx+1}]: {excerpt}")
                else:
                    lines.append(f"- {item.label} ({item.item_type}): {excerpt}")
        else:
            lines.append(bare_item_line.format(label=item.label, item_type=item.item_type))
    return "\n".join(lines)
