from __future__ import annotations

import uuid

from exegesis_engine.state.models import BasketItem, WorkflowCard
from exegesis_engine.audit.payload_sanitizer import sanitize_untrusted_identifier
from exegesis_engine.workflow.card_metadata import (
    MODEL_STATE_METADATA_KEYS,
    basket_card_metadata,
    basket_outline,
    raw_intended_target,
    resolve_run_ids,
    validate_basket_arguments,
    validate_caller_metadata,
)
from exegesis_shared.contracts.actions import materialize_card_actions


# A plan dispatches no model, so it has no failed attempts to record, nor a
# producing provider or runtime: a caller's own claim of any model state must
# not sit beside the engine's statement that no model was dispatched.
_MODEL_STATE_METADATA_KEYS = MODEL_STATE_METADATA_KEYS


class PlanService:
    def plan_from_basket(
        self,
        basket_items: list[BasketItem],
        *,
        prompt: str | None = None,
        instruction: str | None = None,
        context_snippets: dict[str, list[str]] | None = None,
        prior_context_summary: str | None = None,
        metadata: dict[str, object] | None = None,
    ) -> WorkflowCard:
        validate_basket_arguments(
            basket_items,
            prompt=prompt,
            instruction=instruction,
            context_snippets=context_snippets,
            prior_context_summary=prior_context_summary,
        )
        validate_caller_metadata(metadata)

        body = basket_outline(
            basket_items,
            context_snippets,
            prior_context_summary,
            empty_text="Basket is empty. Add context items before planning.",
            bare_item_line="- Use {label} ({item_type})",
        )

        card_metadata = basket_card_metadata(
            basket_items,
            context_snippets,
            metadata,
            excluded_keys=_MODEL_STATE_METADATA_KEYS,
        )

        # Enforce engine-authoritative deterministic plan state. A plan
        # dispatches no model; caller_metadata has already dropped every
        # model-state key a caller supplied, so no claim of a producing
        # provider, runtime or failed attempt sits beside this statement.
        card_metadata["generation_mode"] = "deterministic_fallback"
        card_metadata["model_dispatched"] = False
        card_metadata["model_outcome"] = "not_dispatched"

        action_run_id, source_run_id = resolve_run_ids(card_metadata, "plan")
        intended_target = sanitize_untrusted_identifier(raw_intended_target(card_metadata), prefix="doc", fallback="new_document")
        card_metadata["action_run_id"] = action_run_id
        card_metadata["source_run_id"] = source_run_id
        card_metadata["intended_target"] = intended_target
        card_metadata["target_document_id"] = intended_target
        # The aliases were read into the two normalized fields above.
        for alias in ("target_doc_id", "target_document", "target_path"):
            card_metadata.pop(alias, None)

        card_id = f"plan-{uuid.uuid4()}"
        return WorkflowCard(
            id=card_id,
            card_type="plan",
            title="Plan From Basket",
            body=body,
            metadata=card_metadata,
            actions=materialize_card_actions(
                {"actions": [{"id": "save_to_project", "label": "Save plan", "payload": {"card_id": card_id}}]}
            ),
        )
