"""Generic preview blueprints and provenance reference cleaning for A2UI surfaces."""

from __future__ import annotations

from collections.abc import Sequence
from itertools import islice
from typing import Any

from exegesis_engine.services.a2ui_surface_identity import identity_reference_fingerprint
from exegesis_shared.models.a2ui_candidate import MAX_CANDIDATE_CARD_SCHEMA_IDS, A2UICandidateRecord
from exegesis_shared.models.a2ui_review_preview import (
    PLACEHOLDER_BLOCK_TYPES,
    V1_PLACEHOLDER_SUBTITLE,
    V1_PLACEHOLDER_TITLE,
    canonical_review_preview,
    placeholder_block,
    v1_default_placeholder_blocks,
    v1_placeholder_action,
    v1_preview_shape,
)

REVIEW_EXPORT_GENERIC_CARD_TYPE = "GenericCard"
REVIEW_EXPORT_UNKNOWN_CARD_TYPE = "UnknownCard"
_GENERIC_CARD_SCHEMA_IDS = frozenset(
    {
        REVIEW_EXPORT_GENERIC_CARD_TYPE,
        "a2ui.v1.card.GenericCard",
        "ProposedEditCard",
        "a2ui.v1.card.ProposedEditCard",
        "plan",
        "draft",
        "patch",
        "a2ui.v1.card.plan",
        "a2ui.v1.card.draft",
        "a2ui.v1.card.patch",
    }
)
# The card limit A2UICandidateRecord enforces on card_schema_ids.
_MAX_CANDIDATE_CARDS = MAX_CANDIDATE_CARD_SCHEMA_IDS

# Upper bound for candidate action references allowed during generic preview derivation
# (no model-level count bound exists on action_refs in A2UICandidateRecord;
# bounding action_refs is a deliberate export-side limit).
_MAX_CANDIDATE_ACTION_REFS = 100

# Blocks kept per card in the version 1 placeholder grammar; the CLI
# review-export check (_is_review_safe_generic_preview_blueprint in
# api/commands/a2ui_command.py) refuses a card with more.
_MAX_PREVIEW_BLOCKS_PER_CARD = 100


def _clean_provenance_ref_value(val: Any) -> Any:
    """Return a sanitized, fingerprinted reference string or list of fingerprinted reference strings.

    Rejects non-reference types, multiline text, long text (>500 chars),
    booleans, empty strings, or dictionaries/objects that could contain
    research content or secrets.
    Untrusted input is ALWAYS fingerprinted via identity_reference_fingerprint.
    """
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return identity_reference_fingerprint(val)
    if isinstance(val, str):
        s = val.strip()
        if not s or len(s) > 500 or "\n" in s or "\r" in s:
            return None
        return identity_reference_fingerprint(s)
    if isinstance(val, (list, tuple, set)):
        cleaned_list: list[Any] = []
        for item in val:
            if isinstance(item, bool):
                continue
            if isinstance(item, (int, float)):
                cleaned_list.append(identity_reference_fingerprint(item))
            elif isinstance(item, str):
                s = item.strip()
                if s and len(s) <= 500 and "\n" not in s and "\r" not in s:
                    cleaned_list.append(identity_reference_fingerprint(s))
            if len(cleaned_list) >= _MAX_CANDIDATE_ACTION_REFS:
                break
        return cleaned_list if cleaned_list else None
    return None


def _normalize_placeholder_blocks(raw_blocks: Any) -> list[dict[str, Any]]:
    """Convert raw candidate block references into content-free placeholder blocks."""
    if not isinstance(raw_blocks, Sequence) or isinstance(raw_blocks, (str, bytes)):
        return v1_default_placeholder_blocks()

    normalized: list[dict[str, Any]] = []
    for item in islice(raw_blocks, _MAX_PREVIEW_BLOCKS_PER_CARD):
        if not isinstance(item, dict):
            continue
        block_type = str(item.get("type", "MarkdownBlock"))
        # An unknown type becomes the Markdown placeholder.
        normalized.append(
            placeholder_block(block_type if block_type in PLACEHOLDER_BLOCK_TYPES else "MarkdownBlock")
        )
    return normalized or v1_default_placeholder_blocks()


def _canonicalize_generic_preview_blueprint(
    blueprint: dict[str, Any],
    record: A2UICandidateRecord | None = None,
) -> dict[str, Any]:
    """Canonicalize a stored preview blueprint for the review boundary.

    A version 2 review projection that ``canonical_review_preview`` rebuilds
    exactly from approved literals is returned unchanged, provided its action
    ids match the record's declared action refs in order (otherwise ``{}``).
    That projection is not placeholder-only: it keeps titles, keys and column
    labels that equal an approved UI label, exact block, item and column
    counts up to 100, and real AppAction ids with their canonical labels.
    Research values are always replaced.

    Any other blueprint is rebuilt in the version 1 fixed placeholder grammar:
    titles, labels, actions and block contents become fixed placeholders, card
    types collapse to the generic or unknown type, and cards, blocks and
    actions are bounded by the declared topology limits.
    """
    review = canonical_review_preview(blueprint)
    if review is not None:
        if record is not None and [action["id"] for card in review["cards"] for action in card["actions"]] != [action.get("id") for action in record.action_refs]:
            return {}
        return review
    if not isinstance(blueprint, dict):
        return {}
    cards = blueprint.get("cards")
    if not isinstance(cards, list):
        return {}

    max_cards = _MAX_CANDIDATE_CARDS
    max_actions = _MAX_CANDIDATE_ACTION_REFS
    declared_schemas: list[Any] = []

    if record is not None:
        card_schema_ids = getattr(record, "card_schema_ids", ())
        if isinstance(card_schema_ids, Sequence) and not isinstance(card_schema_ids, (str, bytes)):
            declared_schemas = list(islice(card_schema_ids, _MAX_CANDIDATE_CARDS))
            if declared_schemas:
                max_cards = len(declared_schemas)
        action_refs = getattr(record, "action_refs", ())
        if isinstance(action_refs, Sequence) and not isinstance(action_refs, (str, bytes)):
            try:
                max_actions = min(len(action_refs), _MAX_CANDIDATE_ACTION_REFS)
            except TypeError:
                max_actions = len(list(islice(action_refs, _MAX_CANDIDATE_ACTION_REFS)))

    canonical_cards = []
    for index, card in enumerate(islice(cards, max_cards)):
        if not isinstance(card, dict):
            continue
        if declared_schemas and index < len(declared_schemas):
            schema = declared_schemas[index]
            card_type = (
                REVIEW_EXPORT_GENERIC_CARD_TYPE
                if schema in _GENERIC_CARD_SCHEMA_IDS
                else REVIEW_EXPORT_UNKNOWN_CARD_TYPE
            )
        else:
            card_type = card.get("type")
            if not isinstance(card_type, str):
                card_type = REVIEW_EXPORT_UNKNOWN_CARD_TYPE
            elif card_type not in _GENERIC_CARD_SCHEMA_IDS and card_type not in {
                REVIEW_EXPORT_GENERIC_CARD_TYPE,
                REVIEW_EXPORT_UNKNOWN_CARD_TYPE,
            }:
                card_type = REVIEW_EXPORT_UNKNOWN_CARD_TYPE
            elif card_type in _GENERIC_CARD_SCHEMA_IDS:
                card_type = REVIEW_EXPORT_GENERIC_CARD_TYPE

        raw_blocks = card.get("blocks")
        normalized_blocks = _normalize_placeholder_blocks(raw_blocks)

        raw_actions = card.get("actions")
        action_count = len(raw_actions) if isinstance(raw_actions, list) else 0
        action_count = min(action_count, max_actions)
        canonical_actions = [v1_placeholder_action(i) for i in range(action_count)]

        canonical_cards.append({
            "type": card_type,
            "title": V1_PLACEHOLDER_TITLE,
            "subtitle": V1_PLACEHOLDER_SUBTITLE,
            "blocks": normalized_blocks,
            "actions": canonical_actions if index == 0 else [],
        })

    projected = {"a2ui_version": 1, "cards": canonical_cards}
    return projected if v1_preview_shape(projected) else {}


def derive_generic_preview_blueprint(record: A2UICandidateRecord) -> dict[str, Any]:
    """Return the review-safe component/layout shape without research values.

    A stored ``generic_preview_blueprint`` that canonicalizes to at least one
    card is returned in its canonical form (see
    ``_canonicalize_generic_preview_blueprint``); a stored version 2 review
    projection therefore keeps approved UI labels, exact counts and real
    AppAction ids. Otherwise the blueprint is derived in the version 1
    placeholder grammar, where only card and action counts, the stored block
    topology and whether a card uses the known generic layout survive.
    Sequences are bounded by _MAX_CANDIDATE_CARDS (100) for card schema IDs
    and _MAX_CANDIDATE_ACTION_REFS (100) for action references.
    """
    provenance = getattr(record, "provenance", None)
    if isinstance(provenance, dict) and "generic_preview_blueprint" in provenance:
        stored_blueprint = provenance["generic_preview_blueprint"]
        if isinstance(stored_blueprint, dict):
            canonical = _canonicalize_generic_preview_blueprint(stored_blueprint, record=record)
            if canonical and isinstance(canonical.get("cards"), list) and len(canonical["cards"]) > 0:
                return canonical

    card_schema_ids = getattr(record, "card_schema_ids", ())
    if isinstance(card_schema_ids, Sequence) and not isinstance(card_schema_ids, (str, bytes)):
        safe_card_schema_ids = list(islice(card_schema_ids, _MAX_CANDIDATE_CARDS))
    else:
        safe_card_schema_ids = []

    if not safe_card_schema_ids:
        safe_card_schema_ids = [None]

    action_refs = getattr(record, "action_refs", ())
    if isinstance(action_refs, Sequence) and not isinstance(action_refs, (str, bytes)):
        try:
            action_count = min(len(action_refs), _MAX_CANDIDATE_ACTION_REFS)
        except TypeError:
            # Defense-in-depth for duck-typed/legacy records without len support;
            # _normalize_action_refs guarantees a list for validated records.
            action_count = len(list(islice(action_refs, _MAX_CANDIDATE_ACTION_REFS)))
    else:
        action_count = 0

    actions = [v1_placeholder_action(index) for index in range(action_count)]

    stored_blocks = None
    if isinstance(provenance, dict):
        blocks_data = provenance.get("blocks") or provenance.get("surface_topology")
        if isinstance(blocks_data, list) and len(blocks_data) > 0:
            stored_blocks = blocks_data

    cards = [
        {
            "type": (
                REVIEW_EXPORT_GENERIC_CARD_TYPE
                if card_schema_id in _GENERIC_CARD_SCHEMA_IDS
                else REVIEW_EXPORT_UNKNOWN_CARD_TYPE
            ),
            "title": V1_PLACEHOLDER_TITLE,
            "subtitle": V1_PLACEHOLDER_SUBTITLE,
            "blocks": (
                _normalize_placeholder_blocks(stored_blocks)
                if stored_blocks is not None
                else v1_default_placeholder_blocks()
            ),
            # Action refs are candidate-level, so preserve their total topology
            # once without inventing per-card associations.
            "actions": actions if index == 0 else [],
        }
        for index, card_schema_id in enumerate(safe_card_schema_ids)
    ]

    return {
        # Must be literal 1: _is_review_safe_generic_preview_blueprint in
        # api/commands/a2ui_command.py requires a2ui_version == 1.
        "a2ui_version": 1,
        "cards": cards,
    }


__all__ = [
    "REVIEW_EXPORT_GENERIC_CARD_TYPE",
    "REVIEW_EXPORT_UNKNOWN_CARD_TYPE",
    "derive_generic_preview_blueprint",
]
