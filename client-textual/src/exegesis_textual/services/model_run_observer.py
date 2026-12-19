"""Durable request observation without handing provider payloads to audit logs."""
from __future__ import annotations

import hashlib
from uuid import uuid4

from exegesis_textual.services.model_settings import LOCAL_OPENAI_PROVIDER

LOCAL_CONFIDENTIAL_MODE = "local-confidential"
TRANSCRIPT_TEXT_MODES = frozenset({"draft", "rewrite", "summary", "view"})


class ModelContextPolicyError(ValueError):
    """Fixed user-facing refusal text, safe to display without provider details."""


def is_local_confidential_route(settings, context) -> bool:
    """True only for a configured loopback model serving a local-confidential context."""
    return (
        settings.provider == LOCAL_OPENAI_PROVIDER
        and settings.local_endpoint_configured()
        and context.confidentiality_mode == LOCAL_CONFIDENTIAL_MODE
    )


def carries_restored_transcript_context(context, messages) -> bool:
    """True when local-only history or a transcript basket item would enter the request."""
    return any(message.local_only for message in messages) or bool(
        getattr(context, "basket_contains_transcript", False)
    )


def requests_transcript_text(context, mode) -> bool:
    """True when the action would operate on transcript text or a transcript excerpt.

    Draft, rewrite and summary act on the transcript even when the shell has
    blanked its content, so the mode alone is enough.
    """
    return context.document_type == "transcript" and (
        mode in TRANSCRIPT_TEXT_MODES or bool(context.selected_text.strip())
    )


def validate_model_route_and_context(settings, context, messages, mode, *, active_confidentiality_profile=None) -> None:
    """Refuse a request before any storage write when its route or context is not allowed."""
    local_route = is_local_confidential_route(settings, context)
    if (
        active_confidentiality_profile == "confidential"
        or context.confidentiality_mode == LOCAL_CONFIDENTIAL_MODE
    ) and not local_route:
        raise ModelContextPolicyError("Confidential projects require a loopback model. No request was sent.")
    if not local_route and (
        carries_restored_transcript_context(context, messages)
        or requests_transcript_text(context, mode)
        or (context.document_type == "transcript" and bool(context.document_content))
    ):
        raise ModelContextPolicyError("Transcript text and excerpts cannot enter non-confidential model context. Anonymize and save derived text in a memo or summary first.")


class ModelRunObserver:
    def __init__(self, app):
        self.app = app

    async def begin(self, settings, context, messages, mode, chat_slug):
        if not self.app._project_ready:
            raise ModelContextPolicyError("Open and unlock a project first.")
        service = self.app._engine_adapter.service
        validate_model_route_and_context(
            settings, context, messages, mode,
            active_confidentiality_profile=service.active_confidentiality_profile,
        )
        request = next((message for message in reversed(messages) if message.role == "user"), None)
        # Feedback on a pending proposal is sent inside a prompt that repeats that proposal and its
        # instruction. The instruction message records what the person asked, and names the proposal
        # it revises; the proposal registered from this request names the same message and text.
        feedback = request.proposal_feedback if request is not None else None
        if feedback is not None:
            instruction = feedback.text
        else:
            instruction = request.content if request is not None else None
        if instruction is None or not instruction.strip():
            raise ModelContextPolicyError("Enter a Notebook message before requesting a model response.")
        request_id = f"ui-request-{uuid4().hex}"
        instruction_metadata = {"request_id": request_id, "action": mode}
        if feedback is not None:
            # Stored, like the request id, as a fingerprint at the audit boundary.
            instruction_metadata["revises_patch_id"] = feedback.patch_id
        instruction_id = await self.app._trust_io(service.record_instruction_message,
            instruction, instruction_message_id=f"inst-{request_id}", origin="notebook",
            session_id=f"sessions/{chat_slug}.md", metadata=instruction_metadata)
        metadata = {"request_id": request_id, "instruction_message_id": instruction_id,
                    "configured_model_id": settings.model, "provider": settings.provider, "mode": mode,
                    "context_digest": hashlib.sha256((context.document_content + "\n" + context.basket_context).encode()).hexdigest()}
        await self.app._trust_io(service.record_model_request_event, "started", metadata)
        return service, instruction_id, metadata

    async def finish(self, token, outcome, output, replay):
        service, instruction_id, metadata = token
        if outcome == "completed" and metadata["mode"] not in {"draft", "rewrite"}:
            producer = "unknown"
            if isinstance(replay, dict):
                producer = str(replay.get("model") or replay.get("modelVersion") or "unknown")
            await self.app._trust_io(service.record_model_run,
                metadata["request_id"], producer, instruction_message_id=instruction_id,
                output_text=output, source="user_ui", metadata={"producing_provider": metadata["provider"],
                    "producing_runtime": "openai-compatible-loopback" if metadata["provider"] == "local_openai" else "provider-api",
                    "model_source": "byom" if metadata["provider"] == "local_openai" else "byok",
                    "configured_model_id": metadata["configured_model_id"], "context_digest": metadata["context_digest"]})
        await self.app._trust_io(service.record_model_request_event, outcome, metadata)
