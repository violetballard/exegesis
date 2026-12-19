"""Generated A2UI surfaces of the application service.

A workflow card the engine generates is validated against the engine's A2UI
capability set, captured as a candidate in the project's trust store, and its
lifecycle (rendered, acted on, dismissed, reviewed for promotion) recorded
there. ``ExegesisAppService`` takes these methods from ``GeneratedSurfaceMixin``
under their existing names, so callers, the client's bound methods and tests
reach them on the service as before.
"""
from __future__ import annotations

import dataclasses
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Callable, Literal, overload

from exegesis_engine.api.mutation_checkpoint import _read_connection
from exegesis_engine.api.mutation_lock import holding_mutation_lock
from exegesis_engine.audit.payload_sanitizer import (
    sanitize_untrusted_identifier,
    sanitize_with_redactions,
)
from exegesis_engine.audit.redaction import (
    PROMOTION_REVIEW_SOURCES,
    SIGNED_PROMOTION_REVIEW_EVENT,
    is_valid_redaction_envelope,
)
from exegesis_engine.services.a2ui_surface_identity import _provenance_fingerprint
from exegesis_engine.services.a2ui_surface_lifecycle import (
    A2UISurfaceLifecycle,
    # Re-exported: app_service's callers import it from there.
    _a2ui_reference_fingerprint,
    identity_reference_fingerprint,
    redact_candidate_action_refs,
)
from exegesis_engine.state.models import ProjectItem, ReadOnlyMetadata, WorkflowCard
from exegesis_engine.storage.a2ui_candidates import (
    _ProjectConnectionA2UICandidateStore,
    _find_candidate_for_review_handle,
)
from exegesis_engine.version import APP_VERSION
from exegesis_engine.workflow.executor.executor import is_model_or_provider_source
from exegesis_shared.contracts.actions import materialize_card_actions
from exegesis_shared.contracts.cards import (
    A2UICapabilities,
    KNOWN_CARD_TYPES,
    _unknown_card_safe_actions,
    validate_card_payload_size,
    validate_generic_card,
    validate_known_card,
    validate_proposed_edit_card,
    validate_unknown_card,
)
from exegesis_shared.models.a2ui_candidate import A2UICandidateRecord
from exegesis_shared.models.a2ui_review_preview import (
    PLACEHOLDER_BLOCK_TYPES,
    placeholder_block,
    v1_default_placeholder_blocks,
)

if TYPE_CHECKING:
    from exegesis_engine.storage.project_store import ProjectStore


# What schema validation of a generated card raises when the card is invalid:
# the shared card and action contracts refuse a card with ValueError,
# TypeError, KeyError, AttributeError or PermissionError, and a card nested
# deeper than the interpreter can walk or encode raises RecursionError. Such a
# card falls back to UnknownCard. Any other exception is a defect in the
# validation code itself; it propagates so the capture fails and the card is
# not shown, instead of every card silently becoming an UnknownCard.
_A2UI_CARD_VALIDATION_FAILURES: tuple[type[Exception], ...] = (
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    PermissionError,
    RecursionError,
)


# The columns the candidate store creates or adds when it opens its table.
_A2UI_CANDIDATE_COLUMNS = frozenset({
    "candidate_id", "a2ui_version", "app_version", "capability_set", "schema_ids",
    "card_schema_ids", "action_refs", "validation_status", "validation_errors",
    "provenance", "usage_outcome", "feedback", "promotion_status", "promotion_history",
})


class _LifecycleRead:
    """A generated-surface lifecycle operation that only reads candidates."""

    __slots__ = ("operation",)

    def __init__(self, operation: Callable[[A2UISurfaceLifecycle], Any]) -> None:
        self.operation = operation

    def __call__(self, lifecycle: A2UISurfaceLifecycle) -> Any:
        return self.operation(lifecycle)


# The engine's own A2UI capability set: the one a generated card is validated
# against and the one its candidate record names.
_A2UI_CLIENT_NAME = "developer-preview"
_A2UI_PRIMITIVE_BLOCKS: tuple[str, ...] = (
    "MarkdownBlock",
    "KeyValueBlock",
    "ListBlock",
    "TableBlock",
    "AlertBlock",
    "ProgressBlock",
    "CodeBlock",
)
_A2UI_MAX_PAYLOAD_BYTES = 65536

# The fields a known card type takes from its card's metadata when the card
# carries no card_dict, in order. The flag says a None value is not copied.
_A2UI_KNOWN_CARD_METADATA_FIELDS: dict[str, tuple[tuple[str, bool], ...]] = {
    "RetrievalResultsCard": (("query", False), ("results", False)),
    "BasketCard": (("basket_id", True), ("items", False)),
    "ContextSetCard": (("context_set_id", False), ("items", False)),
    "ContextBudgetCard": (("max_budget", False), ("current_usage", False), ("is_compacted", False)),
    "CompactionBlockCard": (
        ("compaction_id", False),
        ("source_time_start", False),
        ("source_time_end", False),
        ("original_tokens", False),
        ("compacted_tokens", False),
        ("compression_ratio", False),
    ),
    "RecoveredNotebookContextCard": (("entry_count", False), ("query", False), ("entries", False)),
}


class GeneratedSurfaceMixin:
    """Validation, capture and lifecycle of the engine's generated A2UI surfaces.

    The host class supplies what these methods read: ``state``,
    ``_project_store``, ``_audit_log``, ``_record_audit_event``,
    ``_text_provenance``, ``_register_candidate_with_active_checkpoints``,
    ``_action_trace_stack_var``, ``_pending_commit_file_audit_ids_var``,
    ``_last_post_commit_integrity``, ``_last_validated_card`` and ``_mutation_lock``.

    The six public lifecycle writers (capture, rendered, action, dismissal,
    feedback and promotion review) run under the host's mutation lock: the
    client calls them on worker threads outside any action. Capture returns
    the validated card explicitly when the caller needs to publish it.
    """

    @staticmethod
    def _validate_a2ui_surface_card_schema(
        card: WorkflowCard,
        target_schema: str,
        capabilities: A2UICapabilities,
    ) -> tuple[bool, WorkflowCard | None]:
        """Verify type/payload mapping for a target A2UI card schema and return canonical card if valid."""
        try:
            metadata = card.metadata if isinstance(card.metadata, dict) else {}
            raw_blocks = metadata.get("blocks")
            if isinstance(raw_blocks, list) and raw_blocks:
                blocks = raw_blocks
            elif card.body:
                blocks = [{"type": "MarkdownBlock", "markdown": card.body}]
            else:
                blocks = [{"type": "MarkdownBlock", "markdown": card.title or "Untitled"}]

            actions = card.actions if isinstance(card.actions, list) else []

            if target_schema == "ProposedEditCard":
                if card.card_type not in ("patch", "patch_resolution", "ProposedEditCard"):
                    return False, None
                declared_patch_id = metadata.get("patch_id")
                patch_id = declared_patch_id or (card.id if card.card_type in ("patch", "patch_resolution") else None)
                if not patch_id or not isinstance(patch_id, str):
                    return False, None
                if not declared_patch_id:
                    # A card that declares no patch is known only by its own
                    # id, which need not be a patch id; its first button that
                    # names one says which patch it is.
                    for action in actions:
                        if isinstance(action, dict) and isinstance(action.get("payload"), dict):
                            ref_pid = action["payload"].get("patch_id")
                            if isinstance(ref_pid, str) and ref_pid.strip():
                                patch_id = ref_pid.strip()
                                break
                # A declared patch is the one the card is validated as; the
                # contract refuses a preview/apply/reject action that names
                # another, so the card and its buttons cannot disagree.
                card_dict: dict[str, Any] = {
                    "type": "ProposedEditCard",
                    "patch_id": patch_id,
                    "title": card.title or "Untitled",
                    "blocks": blocks,
                    "actions": actions,
                }
                validate_proposed_edit_card(card_dict, strict_actions=True)
                validate_card_payload_size(card_dict, capabilities)
                return GeneratedSurfaceMixin._finish_validated_a2ui_card(
                    card,
                    card_type="ProposedEditCard" if card.card_type in ("patch", "patch_resolution") else card.card_type,
                    title=card_dict["title"],
                    metadata=metadata,
                    actions=actions,
                    capabilities=capabilities,
                )

            elif target_schema == "GenericCard":
                if card.card_type not in ("plan", "draft", "GenericCard"):
                    return False, None
                card_dict = {
                    "type": "GenericCard",
                    "title": card.title or "Untitled",
                    "blocks": blocks,
                    "actions": actions,
                }
                if isinstance(metadata.get("subtitle"), str):
                    card_dict["subtitle"] = metadata["subtitle"]
                validate_generic_card(card_dict, strict_actions=True)
                validate_card_payload_size(card_dict, capabilities)
                return GeneratedSurfaceMixin._finish_validated_a2ui_card(
                    card,
                    card_type=card.card_type,
                    title=card_dict["title"],
                    metadata=metadata,
                    actions=actions,
                    capabilities=capabilities,
                )

            elif target_schema in KNOWN_CARD_TYPES:
                if card.card_type != target_schema:
                    return False, None

                card_dict_raw = metadata.get("card_dict") if isinstance(metadata.get("card_dict"), dict) else None
                if card_dict_raw and card_dict_raw.get("type") == target_schema:
                    # Detect conflicting card_dict_raw attributes before validation
                    if "title" in card_dict_raw and card.title and card_dict_raw["title"] != card.title:
                        return False, None
                    if "actions" in card_dict_raw and isinstance(card.actions, list):
                        if card_dict_raw["actions"] != card.actions:
                            return False, None
                    encoded_raw = json.dumps(card_dict_raw, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
                    if len(encoded_raw) > capabilities.max_payload_bytes:
                        return False, None
                    card_dict = dict(card_dict_raw)
                    if "title" not in card_dict and card.title:
                        card_dict["title"] = card.title
                    if "actions" not in card_dict and actions:
                        card_dict["actions"] = actions
                else:
                    card_dict = {
                        "type": target_schema,
                        "title": card.title or metadata.get("title") or "Untitled",
                    }
                    if actions:
                        card_dict["actions"] = actions
                    elif "actions" in metadata and metadata["actions"] is not None:
                        card_dict["actions"] = metadata["actions"]

                    if "action_selection" in metadata and metadata["action_selection"] is not None:
                        card_dict["action_selection"] = metadata["action_selection"]

                    for key, skip_none in _A2UI_KNOWN_CARD_METADATA_FIELDS.get(target_schema, ()):
                        if key in metadata and not (skip_none and metadata[key] is None):
                            card_dict[key] = metadata[key]

                validate_known_card(card_dict, strict_actions=True)
                validate_card_payload_size(card_dict, capabilities)
                return GeneratedSurfaceMixin._finish_validated_a2ui_card(
                    card,
                    card_type=card.card_type,
                    title=card_dict.get("title") or card.title or "Untitled",
                    metadata=metadata,
                    actions=card_dict.get("actions", []),
                    capabilities=capabilities,
                )

            return False, None
        except _A2UI_CARD_VALIDATION_FAILURES:
            return False, None

    @staticmethod
    def _finish_validated_a2ui_card(
        card: WorkflowCard,
        *,
        card_type: str,
        title: str,
        metadata: dict[str, Any],
        actions: list[Any],
        capabilities: A2UICapabilities,
    ) -> tuple[bool, WorkflowCard | None]:
        """The canonical card once its contract checks passed, or a refusal.

        The card keeps its id, body and metadata and takes the materialized
        actions; it is refused when its manifest is over the payload limit.
        """
        normalized_actions = materialize_card_actions({"actions": actions})
        validated_card = WorkflowCard(
            id=card.id,
            card_type=card_type,
            title=title,
            body=card.body,
            metadata=metadata,
            actions=normalized_actions,
        )
        card_manifest = GeneratedSurfaceMixin._workflow_card_manifest(validated_card)
        encoded_manifest = json.dumps(card_manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        if len(encoded_manifest) > capabilities.max_payload_bytes:
            return False, None
        validate_card_payload_size(card_manifest, capabilities)
        return True, validated_card

    @overload
    def capture_generated_a2ui_surface(
        self, card: WorkflowCard, *, surface_origin: str = "generated", review_version: int = 1,
        return_validated_card: Literal[False] = False,
    ) -> str: ...

    @overload
    def capture_generated_a2ui_surface(
        self, card: WorkflowCard, *, surface_origin: str = "generated", review_version: int = 1,
        return_validated_card: Literal[True],
    ) -> tuple[str, WorkflowCard]: ...

    @holding_mutation_lock
    def capture_generated_a2ui_surface(
        self, card: WorkflowCard, *, surface_origin: str = "generated", review_version: int = 1,
        return_validated_card: bool = False,
    ) -> str | tuple[str, WorkflowCard]:
        """Persist a generated workflow card through AppAction before rendering."""
        candidate_id, validated_card = self._execute_action(
            "capture_generated_a2ui_surface",
            {"card": card, "surface_origin": surface_origin, "review_version": review_version},
            "capture_result",
        )
        self._last_validated_card = validated_card
        if return_validated_card:
            return candidate_id, validated_card
        return candidate_id

    def _materialize_unknown_card_fallback(
        self, card: WorkflowCard, capabilities: A2UICapabilities
    ) -> WorkflowCard:
        """Materialize an UnknownCard fallback that sanitizes payload and retains contract-valid actions.

        The materialized fallback is validated through the shared authoritative
        ``validate_unknown_card`` contract and ``validate_card_payload_size``
        before it is returned.  This prevents oversized or non-normalized
        generated ``card_type`` values from producing another invalid card
        after the original validation failed.
        """
        metadata = card.metadata if isinstance(card.metadata, dict) else {}
        patch_id = metadata.get("patch_id")
        if not patch_id and card.card_type in ("patch", "patch_resolution", "ProposedEditCard"):
            patch_id = card.id
        if isinstance(patch_id, str):
            patch_id = patch_id.strip()
            if not patch_id:
                patch_id = None
        else:
            patch_id = None

        raw_title = card.title if isinstance(card.title, str) else None
        if raw_title is not None:
            normalized_title = raw_title.strip()
        else:
            normalized_title = ""
        title = normalized_title if normalized_title else "Untitled Surface"

        actions = card.actions if isinstance(card.actions, list) else []
        raw_card_dict = {
            "type": card.card_type,
            "title": title,
            "patch_id": patch_id,
            "actions": actions,
        }
        safe_actions = _unknown_card_safe_actions(raw_card_dict, patch_id)

        fallback_body = f"[UnknownCard] Payload validation failed for card '{card.id}'."
        fallback_card_dict: dict[str, Any] = {
            "type": "UnknownCard",
            "title": title,
            "blocks": [{"type": "MarkdownBlock", "markdown": fallback_body}],
            "actions": safe_actions,
        }
        if patch_id:
            fallback_card_dict["patch_id"] = patch_id
        validate_unknown_card(fallback_card_dict, strict_actions=True)
        validate_card_payload_size(fallback_card_dict, capabilities)

        original_card_type = str(metadata.get("original_card_type") or card.card_type)
        original_title = str(metadata.get("original_title") or (card.title if card.title is not None else title))
        orig_body = card.body if card.body is not None else ""
        claimed_output_prov = metadata.get("original_output_provenance")
        if (
            isinstance(claimed_output_prov, dict)
            and isinstance(claimed_output_prov.get("card_sha256"), str)
            and type(claimed_output_prov.get("card_char_count")) is int
        ):
            orig_output_prov = dict(claimed_output_prov)
        else:
            # Missing or incomplete: describe the body the fallback replaced.
            orig_output_prov = self._text_provenance(orig_body, prefix="card")

        fallback_metadata: dict[str, Any] = dict(metadata)
        fallback_metadata.update({
            "card_dict": fallback_card_dict,
            "card_schema_id": "UnknownCard",
            "validation_status": "fallback",
            "original_card_type": original_card_type,
            "original_title": original_title,
            "original_output_provenance": orig_output_prov,
            "original_output_sha256": orig_output_prov["card_sha256"],
            "original_output_char_count": orig_output_prov["card_char_count"],
        })
        if patch_id:
            fallback_metadata["patch_id"] = patch_id

        return WorkflowCard(
            id=card.id,
            card_type="UnknownCard",
            title=title,
            body=fallback_body,
            metadata=fallback_metadata,
            actions=safe_actions,
        )

    def _capture_and_validate_generated_a2ui_surface(
        self, card: WorkflowCard, *, surface_origin: str = "generated", review_version: int = 1,
        opening: ProjectStore | None = None,
    ) -> tuple[str, WorkflowCard]:
        """Capture and validate a generated workflow card, returning candidate_id and validated_card."""
        if type(review_version) is not int or review_version not in {1, 2} or (review_version == 2 and surface_origin != "generated"):
            raise ValueError("Unsupported generated review format")
        metadata = card.metadata if isinstance(card.metadata, dict) else {}

        requested_schema = metadata.get("card_schema_id")
        if not isinstance(requested_schema, str) or not requested_schema.strip():
            requested_schema = None

        if requested_schema:
            target_schema = requested_schema.strip()
        elif card.card_type in ("patch", "patch_resolution", "ProposedEditCard"):
            target_schema = "ProposedEditCard"
        elif card.card_type in ("plan", "draft", "GenericCard"):
            target_schema = "GenericCard"
        elif card.card_type in KNOWN_CARD_TYPES:
            target_schema = card.card_type
        else:
            target_schema = None

        card_schema_id_candidate = target_schema or "UnknownCard"
        cards_supported = list(dict.fromkeys(["GenericCard", card_schema_id_candidate]))

        # Preliminary action_refs from the original card, used only for the
        # capabilities object that drives schema validation.  The final
        # persisted action_refs are derived below from the validated card.
        preliminary_action_refs: list[dict[str, Any]] = []
        raw_actions = card.actions if isinstance(card.actions, list) else []
        for act in raw_actions:
            if isinstance(act, dict):
                try:
                    preliminary_action_refs.extend(self._redacted_a2ui_action_refs([act]))
                except (ValueError, TypeError):
                    continue
        preliminary_action_ids = [str(action["id"]) for action in preliminary_action_refs]


        capabilities = A2UICapabilities(
            a2ui_version=1,
            client_name=_A2UI_CLIENT_NAME,
            cards_supported=tuple(cards_supported),
            primitive_blocks_supported=_A2UI_PRIMITIVE_BLOCKS,
            actions_supported=tuple(preliminary_action_ids),
            max_payload_bytes=_A2UI_MAX_PAYLOAD_BYTES,
            supports_streaming=False,
        )

        is_valid, schema_validated_card = (
            self._validate_a2ui_surface_card_schema(card, target_schema, capabilities)
            if target_schema
            else (False, None)
        )
        if target_schema and is_valid and schema_validated_card is not None:
            card_schema_id = target_schema
            validation_status = "valid"
            validated_card = schema_validated_card
        else:
            card_schema_id = "UnknownCard"
            validation_status = "fallback"
            validated_card = self._materialize_unknown_card_fallback(card, capabilities)

        # Derive action_refs and action_ids from the *validated* card—not the
        # rejected card—so that actions absent from the delivered fallback
        # cannot acquire an acted_on outcome.
        validated_actions = validated_card.actions if isinstance(validated_card.actions, list) else []
        action_refs = self._redacted_a2ui_action_refs(validated_actions)
        action_ids = [str(action["id"]) for action in action_refs]

        card_schema_ids = [card_schema_id]
        cards_supported = list(dict.fromkeys(["GenericCard", card_schema_id]))

        record = A2UICandidateRecord(
            candidate_id=card.id,
            a2ui_version=1,
            # The build's version, not the edition name (which is the client
            # name of the capability set below).
            app_version=APP_VERSION,
            capability_set={
                "a2ui_version": 1,
                "client_name": _A2UI_CLIENT_NAME,
                "cards_supported": cards_supported,
                "primitive_blocks_supported": list(_A2UI_PRIMITIVE_BLOCKS),
                "actions_supported": action_ids,
                "max_payload_bytes": _A2UI_MAX_PAYLOAD_BYTES,
                "supports_streaming": False,
            },
            schema_ids={"card": card_schema_ids, "action": action_ids, "event": []},
            card_schema_ids=card_schema_ids,
            action_refs=action_refs,
            validation_status=validation_status,
            provenance=self._a2ui_surface_provenance(card),
        )
        if review_version == 2 and validation_status == "valid":
            from exegesis_shared.models.a2ui_review_preview import build_review_preview
            blocks = validated_card.metadata.get("blocks") or [{"type": "MarkdownBlock", "markdown": validated_card.body or ""}]
            blueprint = build_review_preview(validated_card.title, blocks, action_refs)
            record = dataclasses.replace(record, provenance={**record.provenance, "generic_preview_blueprint": blueprint})
        candidate_id = self._with_a2ui_surface_lifecycle(
            lambda lifecycle: self._capture_a2ui_surface(lifecycle, record, surface_origin=surface_origin),
            **({"opening": opening} if opening is not None else {}),
        )
        self._register_candidate_with_active_checkpoints(candidate_id)
        return candidate_id, validated_card

    @staticmethod
    def _extract_content_free_blocks(card: WorkflowCard) -> list[dict[str, Any]]:
        """Content-free placeholder blocks that keep the card's block topology.

        Each block becomes the shared placeholder block of its type (an
        unknown type the Markdown one), so no value of the card is copied. A
        card without blocks is described by a Markdown placeholder for its
        body and a key-value one for its items, key or document, or both
        when it has neither.
        """
        metadata = card.metadata if isinstance(card.metadata, dict) else {}
        raw_blocks = metadata.get("blocks")
        if isinstance(raw_blocks, list) and len(raw_blocks) > 0:
            extracted: list[dict[str, Any]] = []
            for item in raw_blocks:
                if len(extracted) >= 100:
                    break
                if not isinstance(item, dict):
                    continue
                block_type = str(item.get("type", "MarkdownBlock"))
                extracted.append(
                    placeholder_block(block_type if block_type in PLACEHOLDER_BLOCK_TYPES else "MarkdownBlock")
                )
            if extracted:
                return extracted

        blocks: list[dict[str, Any]] = []
        if card.body:
            blocks.append(placeholder_block("MarkdownBlock"))
        if metadata.get("items") or metadata.get("key") or metadata.get("document_id"):
            blocks.append(placeholder_block("KeyValueBlock"))
        return blocks or v1_default_placeholder_blocks()

    @staticmethod
    def _redacted_a2ui_action_refs(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Build contract-valid candidate action refs without generated values.

        The lifecycle owns the redaction (and applies it again at capture);
        see ``redact_candidate_action_refs``.
        """
        return redact_candidate_action_refs(actions[:100])

    def _a2ui_surface_provenance(self, card: WorkflowCard) -> dict[str, object]:
        """Build encrypted, content-free links for a generated surface.

        Workflow-card metadata can contain draft text or provider-adapter
        details.  A candidate needs durable correlation to its model/context
        source, but must not copy either payload into its promotion record.
        Raw references are returned for the lifecycle to fingerprint at capture;
        this return value must never be persisted or exported directly.
        Capture derives the normalized action refs from the record itself.
        The card's own text is not kept anywhere: the candidate record holds
        placeholder blocks, redacted action references and fingerprints, and
        no card can be read back from it.
        """
        metadata = card.metadata if isinstance(card.metadata, dict) else {}
        reference_keys = (
            "source_run_id",
            "model_run_id",
            "model_run_ref",
            "context_ref",
            "context_fingerprint",
            "document_id",
            "patch_id",
            "intended_target",
            "target_document_id",
        )
        raw_references: dict[str, Any] = {}
        for key in reference_keys:
            if key in metadata and metadata[key] is not None:
                val = metadata[key]
                if isinstance(val, bool):
                    continue
                if isinstance(val, (int, float)):
                    raw_references[key] = val
                elif isinstance(val, str):
                    val_str = val.strip()
                    if val_str:
                        raw_references[key] = val_str
                elif key in ("document_id", "intended_target", "target_document_id") and is_valid_redaction_envelope(val):
                    raw_references[key] = dict(val)

        # Workflow metadata may carry a shortened display token for the open
        # document. Resolve only an exact match against operational project
        # state so candidate provenance hashes the original identity once.
        current_document_id = self.state.document.current_document_id
        if current_document_id:
            document_keys = ("document_id", "intended_target", "target_document_id")
            display_metadata, _ = sanitize_with_redactions(
                {key: current_document_id for key in document_keys}
            )
            # Draft generation copies intended_target into target_document_id,
            # so either field may carry the other field's display prefix.
            document_tokens = [
                *display_metadata.values(),
                sanitize_untrusted_identifier(current_document_id, prefix="doc"),
            ]
            for key in document_keys:
                reference = raw_references.get(key)
                if reference is not None and reference in document_tokens:
                    raw_references[key] = current_document_id

        for collection_key, target_key in (
            ("basket_item_ids", "basket_item_refs"),
            ("source_basket_item_ids", "source_basket_item_ids"),
        ):
            raw_collection = metadata.get(collection_key)
            if isinstance(raw_collection, (list, tuple, set)):
                items: list[Any] = []
                for item_id in list(raw_collection)[:100]:
                    if item_id is None or isinstance(item_id, bool):
                        continue
                    if isinstance(item_id, (int, float)):
                        items.append(item_id)
                    elif isinstance(item_id, str):
                        s = item_id.strip()
                        if s:
                            items.append(s)
                if items:
                    raw_references[target_key] = items
            elif raw_collection is not None and not isinstance(raw_collection, bool):
                if isinstance(raw_collection, (int, float)):
                    if target_key == "basket_item_refs":
                        raw_references[target_key] = [raw_collection]
                    else:
                        raw_references[target_key] = raw_collection
                elif isinstance(raw_collection, str):
                    item_str = raw_collection.strip()
                    if item_str:
                        if target_key == "basket_item_refs":
                            raw_references[target_key] = [item_str]
                        else:
                            raw_references[target_key] = item_str

        raw_card_type = (
            card.card_type.strip()
            if isinstance(card.card_type, str) and card.card_type.strip()
            else None
        )

        res: dict[str, Any] = {
            "version": 1,
            "provenance_type": "a2ui_captured_provenance_v1",
            "workflow_card_id": card.id,
            "raw_references": raw_references,
            "blocks": self._extract_content_free_blocks(card),
        }
        if raw_card_type:
            res["raw_workflow_card_type"] = raw_card_type
        return res

    def _refuse_untrusted_surface_acknowledgement(self, source: str | None, refusal: str) -> None:
        """Refuse a researcher-side lifecycle write that a model could be making.

        Rendered, action, dismissal and feedback acknowledgements and the
        promotion decision record what the researcher's client saw or chose.
        A named source that is not a trusted interactive or system one, or a
        call nested in any action frame from such a source, is refused (fail
        closed) before the lifecycle is touched. Capture is not guarded: it
        is the server recording a card it built, not a client statement.
        """
        sources = [source] if source is not None else []
        sources.extend(frame.get("source") for frame in self._action_trace_stack_var.get())
        if any(is_model_or_provider_source(value) for value in sources):
            raise PermissionError(refusal)

    @holding_mutation_lock
    def acknowledge_generated_a2ui_surface_rendered(self, candidate_id: str, *, source: str | None = None) -> None:
        """Persist a validated client acknowledgement that a captured card rendered.

        Card construction and server-side capture do not prove delivery to a
        client.  Rendered state is therefore written only when the client
        reports its successful render using this acknowledgement, and a model
        source cannot make it: a rendered card is what lets a card-bound
        decision change state.
        """
        self._refuse_untrusted_surface_acknowledgement(
            source, "Only the researcher's client can acknowledge that a view rendered"
        )
        self._execute_action(
            "acknowledge_generated_a2ui_surface_rendered", {"candidate_id": candidate_id}, "candidate", source=source,
        )

    def get_generated_a2ui_generic_preview(self, candidate_id: str) -> dict[str, Any]:
        """Return a content-free generic preview for one captured A2UI surface.

        The durable candidate remains the local source of truth.  This method
        never returns its card values, action labels, payload values, or raw
        provenance; it only exposes the lifecycle service's fixed-placeholder
        structural blueprint for local review.
        """
        return self._with_a2ui_surface_lifecycle(
            _LifecycleRead(lambda lifecycle: lifecycle.generic_preview_blueprint(candidate_id))
        )

    def get_generated_a2ui_promotion_offer(self, candidate_id: str) -> dict[str, Any] | None:
        return self._with_a2ui_surface_lifecycle(_LifecycleRead(lambda lifecycle: lifecycle.promotion_offer(candidate_id)))

    def get_generated_a2ui_promotion_preview(self, candidate_id: str) -> dict[str, Any] | None:
        return self._with_a2ui_surface_lifecycle(_LifecycleRead(lambda lifecycle: lifecycle.promotion_preview(candidate_id)))

    def _require_human_promotion_review(self, source: str | None, confirmed: bool | None) -> None:
        sources = (source, *(frame.get("source") for frame in self._action_trace_stack_var.get()))
        if any(type(value) is not str or value not in PROMOTION_REVIEW_SOURCES for value in sources):
            raise PermissionError("A view suggestion's promotion is decided only by the researcher")
        if confirmed is not True:
            raise PermissionError("Confirm the view suggestion's promotion decision")

    @holding_mutation_lock
    def review_generated_a2ui_promotion(
        self,
        candidate_id: str,
        *,
        decision: str,
        source: str | None = None,
        confirmed: bool | None = None,
        reviewer_label: str | None = None,
    ) -> A2UICandidateRecord:
        """Run a confirmed, device-signed human review of a generated surface."""
        self._require_human_promotion_review(source, confirmed)
        payload = {"candidate_id": candidate_id, "decision": decision}
        if reviewer_label is not None:
            payload["reviewer_label"] = reviewer_label
        return self._execute_action(
            "review_generated_a2ui_promotion",
            payload,
            "candidate",
            source=source,
            confirmed=confirmed,
        )

    @holding_mutation_lock
    def review_cli_generated_a2ui_promotion(
        self, handle: str, *, decision: str, confirmed: bool, reviewer_label: str | None = None,
    ) -> A2UICandidateRecord:
        """Resolve the opaque handle and dispatch the signed CLI review under one lock."""
        self._require_human_promotion_review("cli", confirmed)
        project_db = self._project_store.db
        candidate = None
        if self._a2ui_candidate_table_is_current(project_db):
            with _read_connection(project_db) as conn:
                store = _ProjectConnectionA2UICandidateStore.read_existing(conn)
                if store is not None:
                    candidate = _find_candidate_for_review_handle(
                        store, handle, project_db.a2ui_candidate_review_digest
                    )
        # The unresolved handle produces a refusal under the open project's audit boundary.
        candidate_id = candidate.candidate_id if candidate is not None else ""
        return self.review_generated_a2ui_promotion(
            candidate_id, decision=decision, source="cli", confirmed=confirmed, reviewer_label=reviewer_label
        )

    def get_generated_a2ui_candidate_provenance(self, candidate_id: str) -> dict[str, Any]:
        """Return the review-safe provenance metadata for one captured A2UI surface candidate."""
        return self._with_a2ui_surface_lifecycle(
            _LifecycleRead(lambda lifecycle: lifecycle.candidate_provenance(candidate_id))
        )

    @holding_mutation_lock
    def record_generated_a2ui_surface_action(
        self, candidate_id: str, *, action_id: str, source: str | None = None
    ) -> None:
        """Acknowledge a non-mutating rendered-card action.

        Patch decisions are recorded only after the executor completes policy,
        confirmation, and exact-target binding. A client acknowledgement must
        not be able to manufacture mutation provenance, and a model source
        cannot make one.
        """
        self._refuse_untrusted_surface_acknowledgement(
            source, "Only the researcher's client can record an action on a view"
        )
        self._execute_action(
            "acknowledge_generated_a2ui_surface_action",
            {"candidate_id": candidate_id, "surface_action_id": action_id},
            "candidate",
            source=source,
        )

    @staticmethod
    def _generated_a2ui_action_target(
        action_id: str,
        payload: dict[str, Any],
    ) -> tuple[str, dict[str, object]] | None:
        if action_id == "save_to_project":
            card_id = payload.get("card_id")
            if isinstance(card_id, str) and card_id:
                return action_id, {"card_id": card_id}
            doc_id = payload.get("document_id") or payload.get("target_document_id")
            if isinstance(doc_id, str) and doc_id:
                return action_id, {"document_id": doc_id}
            return None
        patch_id = payload.get("patch_id")
        if not isinstance(patch_id, str):
            return None
        if action_id == "resolve_patch":
            decision = payload.get("decision")
            if decision == "accepted":
                action_id = "apply_patch"
            elif decision == "rejected":
                action_id = "reject_patch"
            else:
                return None
        return action_id, {"patch_id": patch_id}

    def _prevalidate_generated_a2ui_action(
        self,
        action_id: str,
        payload: dict[str, Any],
        *,
        candidate_required: bool = False,
    ) -> tuple[str, str] | None:
        """Validate A2UI attribution before executing a mutation.

        A trusted client marks generated card decisions as candidate-required.
        Ordinary actions may supply ``metadata.a2ui_candidate_id`` to opt in.
        The ID must identify a verified rendered card whose stored action
        reference declares the exact target.
        """
        metadata = payload.get("metadata")
        if not isinstance(metadata, dict) or "a2ui_candidate_id" not in metadata:
            if candidate_required:
                raise ValueError("A generated card decision requires a verified rendered A2UI candidate")
            return None
        candidate_id = metadata["a2ui_candidate_id"]
        if not isinstance(candidate_id, str) or not candidate_id:
            raise ValueError("metadata.a2ui_candidate_id must be a non-empty string")
        action_target = self._generated_a2ui_action_target(action_id, payload)
        if action_target is None:
            raise ValueError("A2UI candidate metadata is only valid for patch decision or save actions")
        surface_action_id, target = action_target
        self._with_a2ui_surface_lifecycle(
            _LifecycleRead(
                lambda lifecycle: lifecycle.validate_action_binding(
                    candidate_id,
                    action_id=surface_action_id,
                    target=target,
                )
            )
        )
        return candidate_id, surface_action_id

    @staticmethod
    def _attach_post_commit_integrity_to_result(result_obj: Any, outcome: dict[str, Any]) -> Any:
        fields: dict[str, Any] = {
            "post_commit_integrity": outcome.get("post_commit_integrity", "degraded"),
            "post_commit_degraded": bool(outcome.get("degraded", False)),
            "a2ui_lifecycle_status": "reconciliation_failed",
            "a2ui_lifecycle_degraded": True,
        }
        if "lifecycle_failure_type" in outcome:
            fields["a2ui_lifecycle_failure_type"] = outcome["lifecycle_failure_type"]
        if "reconciliation_failure_type" in outcome:
            fields["a2ui_reconciliation_failure_type"] = outcome["reconciliation_failure_type"]
        if hasattr(result_obj, "metadata") and isinstance(result_obj.metadata, dict):
            updated_metadata = dict(result_obj.metadata)
            updated_metadata.update(fields)
            if isinstance(result_obj, ProjectItem):
                return replace(result_obj, metadata=ReadOnlyMetadata(updated_metadata))
            if hasattr(result_obj, "__dataclass_fields__"):
                return replace(result_obj, metadata=updated_metadata)
            try:
                result_obj.metadata = updated_metadata
            except Exception:
                pass
            return result_obj
        elif isinstance(result_obj, dict):
            result_obj.update(fields)
            return result_obj
        return result_obj

    def _record_generated_a2ui_action_after_mutation(
        self,
        candidate_id: str,
        action_id: str,
    ) -> dict[str, Any]:
        """Record a lifecycle action or durably queue its reconciliation.

        The candidate/action binding was validated before execution.  The
        mutation is authoritative once the executor completes. A lifecycle
        write failure is instead stored as a durable reconciliation request,
        which is replayed when the project next opens. If durable reconciliation
        persistence also fails, a structured degraded post-commit integrity
        outcome is recorded.
        """
        try:
            self._with_a2ui_surface_lifecycle(
                lambda lifecycle: lifecycle.record_action(candidate_id, action_id=action_id)
            )
            outcome = {
                "status": "recorded",
                "post_commit_integrity": "verified",
                "degraded": False,
            }
            self._last_post_commit_integrity = outcome
            return outcome
        except Exception as error:
            lifecycle_failure_type = type(error).__name__
            try:
                self._queue_generated_a2ui_action_reconciliation(
                    candidate_id,
                    action_id,
                    failure_type=lifecycle_failure_type,
                )
                metadata = self._a2ui_reconciliation_audit_metadata(candidate_id, action_id)
                outcome = {
                    "status": "reconciliation_pending",
                    "post_commit_integrity": "reconciliation_pending",
                    "degraded": False,
                    "candidate_ref_sha256": metadata["candidate_ref_sha256"],
                    "action_id_sha256": metadata["action_id_sha256"],
                    "lifecycle_failure_type": lifecycle_failure_type,
                }
                self._last_post_commit_integrity = outcome
                return outcome
            except Exception as queue_error:
                queue_failure_type = type(queue_error).__name__
                return self._handle_unpersisted_a2ui_reconciliation_failure(
                    candidate_id,
                    action_id,
                    lifecycle_failure_type=lifecycle_failure_type,
                    queue_failure_type=queue_failure_type,
                    queue_error=queue_error,
                )

    def _handle_unpersisted_a2ui_reconciliation_failure(
        self,
        candidate_id: str,
        action_id: str,
        *,
        lifecycle_failure_type: str,
        queue_failure_type: str,
        queue_error: Exception | None = None,
    ) -> dict[str, Any]:
        metadata = self._a2ui_reconciliation_audit_metadata(candidate_id, action_id)
        degraded_outcome = {
            "status": "degraded",
            "post_commit_integrity": "degraded",
            "degraded": True,
            "candidate_ref_sha256": metadata["candidate_ref_sha256"],
            "action_id_sha256": metadata["action_id_sha256"],
            "lifecycle_failure_type": lifecycle_failure_type,
            "reconciliation_failure_type": queue_failure_type,
        }
        self._last_post_commit_integrity = degraded_outcome
        try:
            self._record_audit_event(
                "a2ui_surface_action_reconciliation_failed",
                {
                    **metadata,
                    "lifecycle_failure_type": lifecycle_failure_type,
                    "reconciliation_failure_type": queue_failure_type,
                    "degraded_post_commit_integrity": True,
                },
            )
        except Exception:
            pass
        try:
            self._record_audit_event(
                "a2ui_surface_action_lifecycle_failed",
                {**metadata, "failure_type": lifecycle_failure_type},
            )
        except Exception:
            pass
        return degraded_outcome

    def _queue_generated_a2ui_action_reconciliation(
        self,
        candidate_id: str,
        action_id: str,
        *,
        failure_type: str,
    ) -> None:
        """Persist a repair without copying generated IDs into audit payloads.

        Once the durable reconciliation row is inserted, audit emission is
        best-effort.  A failure here must not turn an already-committed
        mutation into a caller-visible exception.
        """
        project_db = getattr(self._project_store, "db", None)
        if project_db is None:
            raise RuntimeError("Cannot persist reconciliation without an open project trust store")
        project_db.queue_a2ui_action_reconciliation(
            candidate_id,
            action_id,
            failure_type=failure_type,
        )
        # --- reconciliation row is now durable; audit is best-effort ---
        metadata = self._a2ui_reconciliation_audit_metadata(candidate_id, action_id)
        try:
            self._record_audit_event("a2ui_surface_action_reconciliation_pending", metadata)
        except Exception:
            pass
        try:
            self._record_audit_event(
                "a2ui_surface_action_lifecycle_failed",
                {**metadata, "failure_type": failure_type},
            )
        except Exception:
            pass

    def get_pending_generated_a2ui_action_reconciliations(self) -> list[dict[str, str]]:
        """Return durable A2UI action lifecycle repairs still awaiting replay."""
        if self._project_store is None:
            return []
        return [
            {"candidate_id": pending["candidate_id"], "action_id": pending["action_id"]}
            for pending in self._project_store.db.get_pending_a2ui_action_reconciliations()
        ]

    def _reconcile_pending_generated_a2ui_actions(self) -> None:
        """Replay durable lifecycle repairs after opening the trust store."""
        for pending in self.get_pending_generated_a2ui_action_reconciliations():
            candidate_id = pending["candidate_id"]
            action_id = pending["action_id"]
            try:
                self._with_a2ui_surface_lifecycle(
                    lambda lifecycle: lifecycle.reconcile_action(candidate_id, action_id=action_id)
                )
            except Exception as error:
                # A queued repair can outlive the candidate or become invalid
                # after a schema/policy change.  Keep that durable record for
                # later inspection instead of making one bad repair prevent
                # the project (and its closed demo loop) from reopening,
                # whatever the type of its failure.
                self._record_audit_event(
                    "a2ui_surface_action_reconciliation_retry_failed",
                    {
                        **self._a2ui_reconciliation_audit_metadata(candidate_id, action_id),
                        "failure_type": type(error).__name__,
                    },
                )
                continue
            self._project_store.db.resolve_a2ui_action_reconciliation(candidate_id, action_id)
            self._record_audit_event(
                "a2ui_surface_action_reconciled",
                self._a2ui_reconciliation_audit_metadata(candidate_id, action_id),
            )

    @staticmethod
    def _a2ui_reconciliation_audit_metadata(candidate_id: str, action_id: str) -> dict[str, str]:
        """Return correlatable audit metadata without generated identifiers."""
        return {
            "candidate_ref_sha256": identity_reference_fingerprint(candidate_id),
            "action_id_sha256": identity_reference_fingerprint(action_id),
        }

    @holding_mutation_lock
    def dismiss_generated_a2ui_surface(self, candidate_id: str, *, source: str | None = None) -> A2UICandidateRecord:
        """Persist a dismissal and return the authoritative lifecycle record.

        A teardown acknowledgement that follows a completed AppAction must not
        overwrite its durable mutation outcome. Returning the retained record
        lets callers distinguish that safe no-op from a normal dismissal
        without querying the encrypted candidate store separately. A model
        source cannot dismiss a view on the researcher's behalf.
        """
        self._refuse_untrusted_surface_acknowledgement(
            source, "Only the researcher's client can dismiss a view"
        )
        return self._execute_action(
            "dismiss_generated_a2ui_surface", {"candidate_id": candidate_id}, "candidate", source=source,
        )

    @holding_mutation_lock
    def record_generated_a2ui_surface_feedback(
        self, candidate_id: str, *, feedback: str, source: str | None = None
    ) -> None:
        """Record the researcher's feedback on a view; a model source cannot."""
        self._refuse_untrusted_surface_acknowledgement(
            source, "Only the researcher can give feedback on a view"
        )
        if isinstance(feedback, str) and "\x00" in feedback:
            raise ValueError("feedback must not contain null characters")
        self._execute_action(
            "acknowledge_generated_a2ui_surface_feedback",
            {"candidate_id": candidate_id, "feedback": feedback},
            "candidate",
            source=source,
        )

    @staticmethod
    def _capture_a2ui_surface(lifecycle: A2UISurfaceLifecycle, record: A2UICandidateRecord, *, surface_origin: str = "generated") -> str:
        lifecycle.capture(record, surface_origin=surface_origin)
        return record.candidate_id

    @staticmethod
    def _a2ui_candidate_table_is_current(project_db: Any) -> bool:
        """Whether the candidate table exists with every column its store adds."""
        with _read_connection(project_db) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(a2ui_candidates)").fetchall()}
        return _A2UI_CANDIDATE_COLUMNS <= columns

    def _with_a2ui_surface_lifecycle(
        self, callback: Callable[[A2UISurfaceLifecycle], Any], *,
        track_usage_for: str | None = None, signed_review: tuple[str, str] | None = None,
        opening: ProjectStore | None = None,
    ) -> Any:
        """Run a lifecycle operation on one trust-store connection.

        An operation wrapped in ``_LifecycleRead`` only reads candidates: it
        gets a read-only connection, which does not republish the encrypted
        store and refuses any write. An AppAction acknowledgement captures its
        prior usage inside this transaction for rollback after a failed response.
        A registered action passes the ``opening`` it was admitted with, and the
        operation then uses that opening's trust store instead of the service's.
        """
        readonly = isinstance(callback, _LifecycleRead)
        if self._audit_log is None:
            raise RuntimeError("Project must be opened before recording generated A2UI surfaces")
        project_db = getattr(self._project_store if opening is None else opening, "db", None)
        if project_db is None:
            raise RuntimeError("Project trust store is unavailable for generated A2UI surfaces")
        # Track file-backed audit event IDs written inside the callback so
        # they can be compensated if the outer encrypted-store commit fails.
        # Use context-local bookkeeping established inside the project-store
        # critical section so overlapping lifecycle operations do not collide.
        pending_file_audit_ids: list[str] = []
        # The candidate store creates or migrates its table when it opens; a
        # read-only connection can serve it only once that is done.
        if readonly and not self._a2ui_candidate_table_is_current(project_db):
            readonly = False
        prior_usage = prior_promotion = updated_promotion = None
        signed_event_id = None
        try:
            with (_read_connection(project_db) if readonly else project_db._connect()) as conn:
                token = self._pending_commit_file_audit_ids_var.set(pending_file_audit_ids)
                try:
                    # Derive the required signing key under the store connection.
                    derive_lifecycle_key = getattr(project_db, "a2ui_surface_lifecycle_hmac_key", None)
                    lifecycle_hmac_key = derive_lifecycle_key() if callable(derive_lifecycle_key) else None
                    if not isinstance(lifecycle_hmac_key, (bytes, bytearray)) or not lifecycle_hmac_key:
                        raise RuntimeError("Project trust store cannot sign generated A2UI surfaces")
                    store = _ProjectConnectionA2UICandidateStore(conn)

                    def sign_review(record: A2UICandidateRecord, status: str) -> tuple[str, str]:
                        nonlocal signed_event_id
                        assert signed_review is not None
                        signed_event_id, actor, changed_at = project_db.sign_a2ui_promotion_review(
                            conn,
                            candidate_ref=identity_reference_fingerprint(record.candidate_id),
                            provenance_ref=_provenance_fingerprint(record.provenance),
                            outcome_ref=identity_reference_fingerprint(record.usage_outcome),
                            status=status,
                            source=signed_review[1],
                        )
                        return actor, changed_at

                    lifecycle = A2UISurfaceLifecycle(
                        candidate_store=store,
                        lifecycle_hmac_key=lifecycle_hmac_key,
                        audit_log=self._audit_log,
                        sign_promotion_review=sign_review if signed_review is not None else None,
                        audit_sink=lambda name, metadata: self._record_audit_event(
                            name,
                            metadata,
                            project_connection=conn,
                        ),
                    )
                    if isinstance(track_usage_for, str):
                        prior_usage = conn.execute(
                            "SELECT usage_outcome, feedback FROM a2ui_candidates WHERE candidate_id = ?",
                            (track_usage_for,),
                        ).fetchone()
                    if signed_review is not None:
                        promotion_query = "SELECT promotion_status, promotion_history FROM a2ui_candidates WHERE candidate_id = ?"
                        prior_promotion = conn.execute(promotion_query, (signed_review[0],)).fetchone()
                    result = callback(lifecycle)
                    if signed_review is not None:
                        updated_promotion = conn.execute(promotion_query, (signed_review[0],)).fetchone()
                finally:
                    self._pending_commit_file_audit_ids_var.reset(token)
        except Exception as primary_exc:
            # The project_db._connect() context manager commits on normal
            # exit.  If that commit (or any earlier step) fails, the
            # candidate and project-audit rows roll back automatically.
            # Compensate the file-backed audit events that were already
            # persisted so no orphaned audit state survives. Surface
            # compensation failures while preserving primary exception context.
            if pending_file_audit_ids and self._audit_log is not None:
                try:
                    self._audit_log.delete_events(pending_file_audit_ids)
                except Exception as comp_exc:
                    # Exception text can carry local paths; name the
                    # failures by type and keep both chained.
                    raise RuntimeError(
                        f"A2UI surface lifecycle operation failed ({type(primary_exc).__name__}) and audit "
                        f"compensation also failed ({type(comp_exc).__name__})"
                    ) from primary_exc
            raise
        if signed_event_id is not None:
            self._capture_audit_event_id(
                SIGNED_PROMOTION_REVIEW_EVENT, {"request_id": self._current_request_id}, signed_event_id
            )
        if prior_promotion is not None and updated_promotion is not None and prior_promotion != updated_promotion:
            for checkpoint in self._operation_active_checkpoints():
                checkpoint.register_candidate_promotion_review(result.candidate_id, prior_promotion, updated_promotion)
        if prior_usage is not None:
            prior = (prior_usage[0], prior_usage[1])
            updated = (result.usage_outcome, result.feedback)
            if prior != updated:
                for checkpoint in self._operation_active_checkpoints():
                    checkpoint.register_candidate_usage_update(result.candidate_id, prior, updated)
        return result

    @staticmethod
    def _workflow_card_manifest(card: WorkflowCard) -> dict[str, object]:
        return {
            "id": card.id,
            "card_type": card.card_type,
            "title": card.title,
            "body": card.body,
            "metadata": dict(card.metadata),
            "actions": [dict(action) for action in card.actions],
        }
