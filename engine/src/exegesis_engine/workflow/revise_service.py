from __future__ import annotations

import hashlib
import inspect
import re
import uuid
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable

from exegesis_engine.audit.event_log import AuditLog
from exegesis_engine.drafting.service import DraftingService
from exegesis_engine.patches.patch_model import AUDITED_PROVENANCE_KEYS, PatchMetadataKey, PatchProposal
from exegesis_engine.patches.patch_service import PatchService
from exegesis_engine.state.models import BasketItem, WorkflowCard
from exegesis_engine.workflow.card_metadata import (
    ALWAYS_STATED_MODEL_STATE_KEYS,
    basket_card_metadata,
    basket_outline,
    caller_metadata,
    raw_intended_target,
    resolve_run_ids,
    validate_basket_arguments,
    validate_caller_metadata,
    validate_context_snippets,
)
from exegesis_engine.audit.payload_sanitizer import (
    is_sensitive_key,
    sanitize_untrusted_identifier,
)
from exegesis_engine.services.confidentiality_profile import (
    CONFIDENTIAL_PROFILE,
    STANDARD_PROFILE,
    enforces_confidentiality,
    parse_confidentiality_profile,
)
from exegesis_engine.services.policy_gate import DEFAULT_LOCAL_LLM_BASE_URL, PolicyGate
from exegesis_engine.workflow.metadata_keys import (
    ALLOWED_CONTENT_FREE_BASKET_PAYLOAD_KEYS,
    ALLOWED_CONTENT_FREE_SOURCE_METADATA_KEYS,
    KNOWN_FALLBACK_ATTEMPT_STATUSES,
    MODEL_STATE_METADATA_KEYS,
)
from exegesis_shared.contracts.actions import materialize_card_actions
from exegesis_shared.contracts.generation_limits import (
    MAX_GENERATED_TEXT_CHARS,
    MODEL_REPLY_TOO_LARGE_MESSAGE,
    validate_proposal_text_size,
)

from exegesis_shared.utils.document_names import is_transcript_document_path


_KNOWN_FALLBACK_ATTEMPT_STATUSES = KNOWN_FALLBACK_ATTEMPT_STATUSES


_MODEL_STATE_METADATA_KEYS = MODEL_STATE_METADATA_KEYS

# A reply's failed attempts are each stored on the card or patch and written
# as one audit event. Past this many, the rest are counted, not recorded, so a
# reply cannot multiply audit writes without bound.
_MAX_RECORDED_FALLBACK_ATTEMPTS = 32

_MODEL_ADAPTER_ALLOWED_METADATA_KEYS = frozenset({
    "source_run_id",
    "action_run_id",
    "run_id",
    "intended_target",
    "target_document_id",
    "target_document",
    "target_path",
    "basket_item_ids",
    "item_count",
    "snippet_count",
    "target_tokens",
    "doc_version",
    "plan_card_id",
    "source",
    "priority",
    "title_hint",
    "instruction_message_id",
})

# Remote basket references are assigned for the request, independently of the
# identities used in local workflow records.
_REMOTE_ADAPTER_LOCAL_METADATA_KEYS = frozenset({
    "intended_target", "target_document_id", "target_document", "target_path",
    "basket_item_ids", "doc_version", "title_hint",
})

_TRANSCRIPT_ALIASES = frozenset({
    "transcript",
    "transcripts",
    "transcript_text",
    "transcript_content",
    "audio_transcript",
    "interview_transcript",
    "video_transcript",
    "meeting_transcript",
    "call_transcript",
    "raw_transcript",
})

_ALLOWED_CONTENT_FREE_BASKET_PAYLOAD_KEYS = ALLOWED_CONTENT_FREE_BASKET_PAYLOAD_KEYS

_ALLOWED_CONTENT_FREE_SOURCE_METADATA_KEYS = ALLOWED_CONTENT_FREE_SOURCE_METADATA_KEYS


# The fields of an item, and of its source metadata, that name its type or
# where its source lies.
_TRANSCRIPT_PAYLOAD_TYPE_KEYS = (
    "item_type",
    "document_type",
    "source_document_type",
    "source_type",
    "canonical_type",
    "type",
    "mime_type",
    "document_kind",
    "source_kind",
    "content_type",
)
_TRANSCRIPT_SOURCE_METADATA_TYPE_KEYS = tuple(
    key for key in _TRANSCRIPT_PAYLOAD_TYPE_KEYS if key != "source_document_type"
)
# An excerpt names its source by document id, so the ids are read as paths too.
_TRANSCRIPT_PAYLOAD_PATH_KEYS = ("path", "relative_path", "source_path", "doc_id", "document_id", "source_document_id")
_TRANSCRIPT_SOURCE_METADATA_PATH_KEYS = ("path", "relative_path", "source_path")


def is_transcript_type(value: object) -> bool:
    """Whether a type field's value is one of the names for a transcript."""
    return isinstance(value, str) and value.casefold().strip() in _TRANSCRIPT_ALIASES


def basket_item_declares_transcript(item: BasketItem) -> bool:
    """Whether a basket item says, by its own type fields or paths, that it is a transcript.

    This reads only what the item carries. The application service adds the
    store's word for a source the item names; both use this rule for the item
    itself, so what counts as a transcript is stated here once.
    """
    if is_transcript_type(item.item_type):
        return True
    payload = item.payload or {}
    source_meta = payload.get("source_metadata")
    if not isinstance(source_meta, dict):
        source_meta = {}
    type_values = [payload.get(key) for key in _TRANSCRIPT_PAYLOAD_TYPE_KEYS]
    type_values.extend(source_meta.get(key) for key in _TRANSCRIPT_SOURCE_METADATA_TYPE_KEYS)
    if any(is_transcript_type(value) for value in type_values):
        return True
    path_values = [payload.get(key) for key in _TRANSCRIPT_PAYLOAD_PATH_KEYS]
    path_values.extend(source_meta.get(key) for key in _TRANSCRIPT_SOURCE_METADATA_PATH_KEYS)
    return any(is_transcript_document_path(value) for value in path_values)


_REMOTE_BASKET_ITEM_TYPES = frozenset({
    "document", "excerpt", "note", "memo", "transcript", "draft", "plan", "session",
})
_REMOTE_BASKET_VERSION_KEYS = ("captured_source_version_id", "source_version_id", "version_id")
_REMOTE_BASKET_VERSION_ID = re.compile(
    r"(?:v?[0-9]+(?:\.[0-9]+)*|[0-9a-fA-F]{16,64}|"
    r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"
)
_REMOTE_BASKET_TEXT_KEYS = ("content", "text", "selected_text", "excerpt_text", "snippet")
_WITHHELD_TRANSCRIPT_LABEL = "[withheld transcript]"

# The payload flag a withheld item carries once its source has been reduced.
_WITHHELD_SOURCE_ITEM_FLAG = "full_source_item_withheld"


def _basket_item_is_withheld_from_adapter(item: BasketItem) -> bool:
    """Whether a non-local adapter may be sent only the reduced form of an item.

    An item that declares itself a transcript is one. So is an item a caller
    has already reduced: the application service asks the store too, and an
    item the store alone knows as a transcript reaches this service flagged as
    withheld. The service honours that verdict even if the item's type and
    payload do not identify it as a transcript.
    """
    if basket_item_declares_transcript(item):
        return True
    payload = item.payload or {}
    return payload.get(_WITHHELD_SOURCE_ITEM_FLAG) is True


def _remote_context_references(item_ids: Iterable[str]) -> dict[str, str]:
    return {
        item_id: f"context-item-{position}"
        for position, item_id in enumerate(dict.fromkeys(item_ids), start=1)
    }


def _project_remote_basket_item(item: BasketItem, reference: str, *, withheld: bool) -> BasketItem:
    """Carry the profile's allowed text using a reference with no local label or path."""
    payload: dict[str, Any] = {}
    raw_payload = item.payload or {}
    for key in _REMOTE_BASKET_VERSION_KEYS:
        value = raw_payload.get(key)
        if isinstance(value, str) and len(value) <= 64 and _REMOTE_BASKET_VERSION_ID.fullmatch(value):
            payload[key] = value
    if withheld:
        payload[_WITHHELD_SOURCE_ITEM_FLAG] = True
    else:
        for key in _REMOTE_BASKET_TEXT_KEYS:
            value = raw_payload.get(key)
            if isinstance(value, str) and "\x00" not in value:
                payload[key] = value
    item_type = item.item_type.strip().casefold() if isinstance(item.item_type, str) else "source"
    return BasketItem(
        id=reference,
        item_type=item_type if item_type in _REMOTE_BASKET_ITEM_TYPES else "source",
        label=_WITHHELD_TRANSCRIPT_LABEL if withheld else reference,
        payload=payload,
    )


def _sanitize_model_adapter_metadata(
    meta: dict[str, object] | None, *, remote_capable: bool,
) -> dict[str, object]:
    if not meta or not isinstance(meta, dict):
        return {}
    sanitized: dict[str, object] = {}
    for k, v in meta.items():
        if not isinstance(k, str):
            continue
        if k not in _MODEL_ADAPTER_ALLOWED_METADATA_KEYS:
            continue
        if remote_capable and k in _REMOTE_ADAPTER_LOCAL_METADATA_KEYS:
            continue
        if k in _MODEL_STATE_METADATA_KEYS or is_sensitive_key(str(k)):
            continue
        if k in ("source_run_id", "run_id"):
            clean_run = sanitize_untrusted_identifier(v, prefix="run")
            if clean_run is not None:
                sanitized[k] = clean_run
        elif isinstance(v, bool):
            sanitized[k] = v
        elif isinstance(v, (int, float)):
            sanitized[k] = v
        elif isinstance(v, str):
            if "\x00" not in v:
                sanitized[k] = v
        elif isinstance(v, (list, tuple)):
            if all(isinstance(item, (str, int)) and not (isinstance(item, str) and "\x00" in item) for item in v):
                sanitized[k] = list(v)
    return sanitized


def _validate_clean_text(val: object, name: str) -> None:
    if not isinstance(val, str):
        raise TypeError(f"{name} must be a string")
    if "\x00" in val:
        raise ValueError(f"{name} cannot contain null bytes")


def _is_valid_generated_text(val: object) -> bool:
    if not isinstance(val, str) or "\x00" in val:
        return False
    try:
        val.encode("utf-8")
    except UnicodeEncodeError:
        # An unpaired surrogate, which a JSON reply can carry as an escape. The
        # store and every hash of the text need UTF-8, so this is not a reply.
        return False
    return True


def _usable_context_snippets(snippets: object) -> dict[str, list[str]]:
    """The snippets of sanitized metadata that are still text.

    Sanitizing caller metadata replaces a snippet it treats as content with
    a redaction envelope; an envelope says nothing a model can use, so it is
    dropped rather than handed to the adapter.
    """
    if not isinstance(snippets, dict):
        return {}
    usable: dict[str, list[str]] = {}
    for key, values in snippets.items():
        if not isinstance(key, str) or not isinstance(values, list):
            continue
        texts = [value for value in values if isinstance(value, str)]
        if texts:
            usable[key] = texts
    return usable


def _sanitize_model_error(exc: Exception) -> str:
    exc_cls = type(exc).__name__.replace("\x00", "").strip() or "Exception"
    raw = str(exc).strip().replace("\x00", "")
    if not raw:
        return exc_cls
    msg_hash = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{exc_cls}: [fingerprint:{msg_hash}]"


def _dispatch_callable_adapter(adapter: Any, **kwargs: Any) -> Any:
    """Invoke a callable model adapter matching its accepted keyword arguments without retrying on execution error."""
    # Only the signature lookup is guarded. An error raised by the adapter
    # itself must reach the caller: catching it here would call the adapter a
    # second time and report a keyword mismatch in place of its failure.
    try:
        sig = inspect.signature(adapter)
    except (ValueError, TypeError):
        return adapter(**kwargs)
    has_var_keyword = any(
        param.kind == inspect.Parameter.VAR_KEYWORD
        for param in sig.parameters.values()
    )
    if has_var_keyword:
        return adapter(**kwargs)
    filtered_kwargs = {
        k: v
        for k, v in kwargs.items()
        if k in sig.parameters
        and sig.parameters[k].kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    }
    return adapter(**filtered_kwargs)


@dataclass(frozen=True)
class _ReviseModelConfiguration:
    adapter: Any
    policy_gate: PolicyGate | None
    fallback_profile: str

    @property
    def confidentiality_profile(self) -> str:
        return getattr(self.policy_gate, "confidentiality_profile", self.fallback_profile)

    def enforce_adapter_policy(self) -> None:
        if self.policy_gate is not None:
            self.policy_gate.enforce_adapter_locality(self.adapter)
        elif enforces_confidentiality(self.confidentiality_profile):
            gate = PolicyGate(
                confidentiality_profile=CONFIDENTIAL_PROFILE,
                llm_base_url=DEFAULT_LOCAL_LLM_BASE_URL,
            )
            gate.enforce_adapter_locality(self.adapter)


@dataclass(frozen=True)
class ReviseProjectBinding:
    audit_log: AuditLog | None
    audit_sink: Callable[[str, dict[str, object] | None], None] | None
    policy_gate: PolicyGate | None
    confidentiality_profile: str


class ReviseService:
    def __init__(
        self,
        audit_log: AuditLog | None = None,
        patch_service: PatchService | None = None,
        audit_sink: Callable[[str, dict[str, object] | None], None] | None = None,
        model_adapter: Any = None,
        policy_gate: PolicyGate | None = None,
        confidentiality_profile: str = CONFIDENTIAL_PROFILE,
    ) -> None:
        self._configure_model(model_adapter, policy_gate, confidentiality_profile)
        self._drafting = DraftingService()
        self._audit = audit_log
        self._audit_sink = audit_sink
        self._patches = (
            patch_service
            if patch_service is not None
            else PatchService(audit_log=audit_log, audit_sink=audit_sink)
        )
        if audit_sink is not None and hasattr(self._patches, "audit_sink"):
            self._patches.audit_sink = audit_sink

    def _configure_model(self, adapter: Any, policy_gate: PolicyGate | None, profile: str) -> None:
        self._model_configuration = _ReviseModelConfiguration(
            adapter, policy_gate, parse_confidentiality_profile(profile),
        )

    def install_model_adapter(self, adapter: Any, *, project_gate: PolicyGate | None = None) -> None:
        """Install an adapter, retaining the current policy when no project gate is supplied."""
        if project_gate is None:
            self._model_configuration = replace(self._model_configuration, adapter=adapter)
        else:
            self._configure_model(adapter, project_gate, project_gate.confidentiality_profile)

    def project_binding(self) -> ReviseProjectBinding:
        return ReviseProjectBinding(
            self.audit_log, self.audit_sink, self.policy_gate, self.confidentiality_profile,
        )

    def install_project_binding(self, binding: ReviseProjectBinding) -> None:
        self.audit_log = binding.audit_log
        self.audit_sink = binding.audit_sink
        self._configure_model(self.model_adapter, binding.policy_gate, binding.confidentiality_profile)

    def uses_patch_service(self, patch_service: PatchService) -> bool:
        return self._patches is patch_service

    @property
    def model_adapter(self) -> Any:
        return self._model_configuration.adapter

    @model_adapter.setter
    def model_adapter(self, adapter: Any) -> None:
        self.install_model_adapter(adapter)

    @property
    def policy_gate(self) -> PolicyGate | None:
        return self._model_configuration.policy_gate

    @policy_gate.setter
    def policy_gate(self, gate: PolicyGate | None) -> None:
        self._model_configuration = replace(self._model_configuration, policy_gate=gate)

    @property
    def confidentiality_profile(self) -> str:
        return self._model_configuration.confidentiality_profile

    @confidentiality_profile.setter
    def confidentiality_profile(self, profile: str) -> None:
        self._model_configuration = replace(
            self._model_configuration, fallback_profile=parse_confidentiality_profile(profile),
        )

    @property
    def audit_log(self) -> AuditLog | None:
        return self._audit

    @audit_log.setter
    def audit_log(self, audit_log: AuditLog | None) -> None:
        self._audit = audit_log
        if self._patches is not None:
            self._patches.audit_log = audit_log

    @property
    def audit_sink(self) -> Callable[[str, dict[str, object] | None], None] | None:
        return self._audit_sink

    @audit_sink.setter
    def audit_sink(self, audit_sink: Callable[[str, dict[str, object] | None], None] | None) -> None:
        self._audit_sink = audit_sink
        if self._patches is not None:
            self._patches.audit_sink = audit_sink

    def _record_audit(self, name: str, metadata: dict[str, object] | None = None) -> None:
        if self._audit_sink is not None:
            self._audit_sink(name, metadata)
        elif self._audit is not None:
            self._audit.record(name=name, metadata=metadata)

    def _record_model_reply(
        self,
        gen_res: Any,
        meta: dict[str, object],
        *,
        adapter: Any,
        model_outcome: str,
        source_run_id: str,
        action_run_id: str,
    ) -> tuple[str | None, str, str]:
        """Record what a dispatched adapter call produced and who produced it.

        Writes the adapter's identity, the failed attempts, and the producing
        model, provider and runtime into ``meta`` and records one audit event
        per failed attempt. Returns ``(text, model_outcome, source_run_id)``:
        ``text`` is the reply's text when the call succeeded and ``None``
        otherwise, and ``source_run_id`` is the run the reply names, if any.
        """
        reply_text = gen_res.get("text") if isinstance(gen_res, dict) else gen_res
        if isinstance(reply_text, str) and len(reply_text) > MAX_GENERATED_TEXT_CHARS:
            raise ValueError(MODEL_REPLY_TOO_LARGE_MESSAGE)
        text: str | None = None
        raw_adapter_model = getattr(adapter, "model_id", None)
        adapter_model_id = sanitize_untrusted_identifier(raw_adapter_model, prefix="model") if raw_adapter_model else None
        meta["model_id"] = adapter_model_id or "unknown"

        raw_adapter_provider = getattr(adapter, "provider", None) or getattr(adapter, "provider_kind", None) or getattr(adapter, "provider_id", None)
        if raw_adapter_provider:
            meta["provider"] = sanitize_untrusted_identifier(raw_adapter_provider, prefix="provider", fallback="unknown")
        elif getattr(adapter, "is_local", False):
            meta["provider"] = "local"
        else:
            meta["provider"] = "unknown"

        raw_adapter_runtime = getattr(adapter, "runtime", None) or getattr(adapter, "runtime_kind", None) or getattr(adapter, "runtime_id", None)
        if raw_adapter_runtime:
            meta["runtime"] = sanitize_untrusted_identifier(raw_adapter_runtime, prefix="runtime", fallback="unknown")
        elif getattr(adapter, "is_local", False):
            meta["runtime"] = "local_runtime"
        else:
            meta["runtime"] = "unknown"

        producing_model_id = "unknown"
        producing_provider = "unknown"
        producing_runtime = "unknown"

        if isinstance(gen_res, dict):
            if "run_id" in gen_res and gen_res["run_id"] is not None:
                source_run_id = sanitize_untrusted_identifier(gen_res["run_id"], prefix="run", fallback=source_run_id)
                meta["source_run_id"] = source_run_id
            raw_fallback_attempts = gen_res.get("fallback_attempts") or gen_res.get("attempts") or []
            sanitized_fallback_attempts = []
            failed_attempt_count = 0
            # Every failed attempt's run is checked against the reply's run,
            # recorded or not: a failed attempt owns no text.
            failed_attempt_run_ids: set[str] = set()
            if isinstance(raw_fallback_attempts, (list, tuple)):
                for att in raw_fallback_attempts:
                    if isinstance(att, dict):
                        raw_status = str(att.get("status") or "").strip().lower()
                        norm_status = raw_status if raw_status in _KNOWN_FALLBACK_ATTEMPT_STATUSES else "failed"
                        if raw_status in _KNOWN_FALLBACK_ATTEMPT_STATUSES or att.get("is_success") is False:
                            failed_attempt_count += 1
                            reported_run = sanitize_untrusted_identifier(att.get("run_id"), prefix="run")
                            if reported_run == "unknown":
                                reported_run = None
                            if reported_run is not None:
                                failed_attempt_run_ids.add(reported_run)
                            if len(sanitized_fallback_attempts) >= _MAX_RECORDED_FALLBACK_ATTEMPTS:
                                continue
                            att_entry = {
                                "status": norm_status,
                                "non_authoring": True,
                                "authorship_claim": False,
                                "source_run_id": source_run_id,
                                "action_run_id": action_run_id,
                            }
                            for key, raw, prefix in (
                                ("model_id", att.get("model_id") or att.get("model"), "model"),
                                ("provider", att.get("provider"), "provider"),
                                ("runtime", att.get("runtime"), "runtime"),
                                ("instruction_message_id", meta.get("instruction_message_id"), "instruction-message"),
                            ):
                                identifier = sanitize_untrusted_identifier(raw, prefix=prefix)
                                if identifier and identifier != "unknown":
                                    att_entry[key] = identifier
                            if reported_run is not None:
                                att_entry["run_id"] = reported_run
                            if error := att.get("error"):
                                err_bytes = str(error).encode("utf-8", errors="replace")
                                att_entry["error_fingerprint"] = hashlib.sha256(err_bytes).hexdigest()[:16]
                            sanitized_fallback_attempts.append(att_entry)
                            self._record_audit(
                                name="workflow.model_fallback_attempt",
                                metadata=att_entry,
                            )
            if sanitized_fallback_attempts:
                meta["fallback_attempts"] = sanitized_fallback_attempts
                # The number the reply reported; it exceeds the recorded list
                # when attempts past the bound were counted only.
                meta["fallback_attempts_count"] = failed_attempt_count

            res_model = gen_res.get("producing_model_id") or gen_res.get("model_id")
            if res_model is not None and str(res_model).strip():
                producing_model_id = sanitize_untrusted_identifier(res_model, prefix="model", fallback="unknown")
            # The producer is what the reply reports. A reply that
            # does not name its provider or runtime leaves them
            # "unknown", as a plain-text reply does: the adapter's own
            # configured identity stays in "provider" and "runtime"
            # and is not stated as the producer, since a routing
            # adapter may have answered from elsewhere.
            res_provider = gen_res.get("producing_provider") or gen_res.get("provider")
            if res_provider is not None and str(res_provider).strip():
                producing_provider = sanitize_untrusted_identifier(res_provider, prefix="provider", fallback="unknown")
            res_runtime = gen_res.get("producing_runtime") or gen_res.get("runtime")
            if res_runtime is not None and str(res_runtime).strip():
                producing_runtime = sanitize_untrusted_identifier(res_runtime, prefix="runtime", fallback="unknown")
            raw_text = gen_res.get("text")
            if raw_text is not None:
                if not _is_valid_generated_text(raw_text):
                    model_outcome = "malformed_response"
                elif raw_text.strip():
                    text = raw_text
                    model_outcome = "success"
                else:
                    model_outcome = "empty_response"
            elif "error" in gen_res:
                model_outcome = "error"
            else:
                model_outcome = "malformed_response"

            if model_outcome == "success" and source_run_id in failed_attempt_run_ids:
                model_outcome = "malformed_response"
                # A failed attempt owns no text: the caller falls back to its
                # own text.
                text = None
        elif isinstance(gen_res, str):
            if not _is_valid_generated_text(gen_res):
                model_outcome = "malformed_response"
            elif gen_res.strip():
                text = gen_res
                model_outcome = "success"
            else:
                model_outcome = "empty_response"
        elif gen_res is None:
            if model_outcome != "error":
                model_outcome = "empty_response"
        else:
            model_outcome = "malformed_response"

        # A text that is not used is attributed to no one: the caller removes
        # the producing fields for every other outcome.
        if model_outcome == "success":
            meta["producing_model_id"] = producing_model_id
            meta["producing_provider"] = producing_provider
            meta["producing_runtime"] = producing_runtime
        return text, model_outcome, source_run_id

    def draft_from_basket(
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
        if instruction is not None:
            _validate_clean_text(instruction, "instruction")
            if not instruction.strip():
                raise ValueError("instruction cannot be empty or whitespace only")
        validate_caller_metadata(metadata)

        raw_instruction = (
            instruction
            or prompt
            or (metadata or {}).get("instruction")
            or (metadata or {}).get("prompt")
        )
        instruction_text = (
            raw_instruction.strip()
            if isinstance(raw_instruction, str) and raw_instruction.strip()
            else None
        )

        card_metadata = basket_card_metadata(
            basket_items,
            context_snippets,
            metadata,
            excluded_keys=_MODEL_STATE_METADATA_KEYS,
        )

        action_run_id, source_run_id = resolve_run_ids(card_metadata, "draft")
        card_metadata["action_run_id"] = action_run_id
        card_metadata["source_run_id"] = source_run_id

        model = self._model_configuration
        adapter = model.adapter
        remote_capable = not enforces_confidentiality(model.confidentiality_profile)
        adapter_metadata = _sanitize_model_adapter_metadata(card_metadata, remote_capable=remote_capable)
        adapter_metadata["action_run_id"] = action_run_id
        adapter_metadata["source_run_id"] = source_run_id

        effective_basket_items = basket_items
        adapter_snippets = context_snippets
        adapter_prior_context_summary = prior_context_summary
        withheld_item_ids: set[str] = set()
        if remote_capable:
            # The prior summary is written by the session's compaction, and no
            # basket item says what it is drawn from, so it cannot be told
            # apart from transcript context: under this profile it stays here,
            # as an unclassifiable snippet does.
            adapter_prior_context_summary = None
            withheld_item_ids = {item.id for item in basket_items if _basket_item_is_withheld_from_adapter(item)}
            references = _remote_context_references(item.id for item in basket_items)
            effective_basket_items = [
                _project_remote_basket_item(item, references[item.id], withheld=item.id in withheld_item_ids)
                for item in basket_items
            ]
            if effective_basket_items:
                adapter_metadata["basket_item_ids"] = [item.id for item in effective_basket_items]
            # A transcript's excerpts are transcript text as well, and a snippet
            # that belongs to no basket item cannot be classified at all: the
            # adapter is sent only the snippets of the items it is sent in full.
            if context_snippets is not None:
                sendable_item_ids = {item.id for item in basket_items} - withheld_item_ids
                adapter_snippets = {
                    references[item_id]: snippets
                    for item_id, snippets in context_snippets.items()
                    if item_id in sendable_item_ids
                }
        # Record the policy this call enforced, under the application's names,
        # so the card does not read as if every item went out in full. A
        # caller's own value under these names never stands in for it.
        context_policy = {
            "confidentiality_profile": (
                STANDARD_PROFILE if remote_capable else CONFIDENTIAL_PROFILE
            ),
            "full_source_items_withheld": bool(withheld_item_ids),
            "withheld_source_item_count": len(withheld_item_ids),
        }
        card_metadata.update(context_policy)
        effective_instruction = instruction_text or adapter_prior_context_summary or ""

        body: str | None = None
        model_dispatched = False
        model_outcome = "not_dispatched"
        if adapter is not None:
            model.enforce_adapter_policy()
            model_dispatched = True
            gen_res = None
            try:
                if hasattr(adapter, "generate_draft") and callable(getattr(adapter, "generate_draft")):
                    # Offered the prior summary as a callable adapter is; an
                    # adapter whose method does not take it is not sent it.
                    gen_res = _dispatch_callable_adapter(
                        adapter.generate_draft,
                        prompt=effective_instruction,
                        context_items=effective_basket_items,
                        context_snippets=adapter_snippets or {},
                        prior_context_summary=adapter_prior_context_summary,
                        metadata=adapter_metadata,
                    )
                elif callable(adapter):
                    gen_res = _dispatch_callable_adapter(
                        adapter,
                        basket_items=effective_basket_items,
                        context_snippets=adapter_snippets,
                        prior_context_summary=adapter_prior_context_summary,
                        instruction=effective_instruction,
                        prompt=effective_instruction,
                        metadata=adapter_metadata,
                    )
                else:
                    model_dispatched = False
            except Exception as exc:
                gen_res = None
                model_outcome = "error"
                card_metadata["model_error"] = _sanitize_model_error(exc)

            if model_dispatched:
                body, model_outcome, source_run_id = self._record_model_reply(
                    gen_res,
                    card_metadata,
                    adapter=adapter,
                    model_outcome=model_outcome,
                    source_run_id=source_run_id,
                    action_run_id=action_run_id,
                )

        card_metadata["model_dispatched"] = model_dispatched
        card_metadata["model_outcome"] = model_outcome
        if model_outcome != "success":
            card_metadata.pop("producing_model_id", None)
            card_metadata.pop("producing_provider", None)
            card_metadata.pop("producing_runtime", None)
        if not model_dispatched:
            for k in _MODEL_STATE_METADATA_KEYS - ALWAYS_STATED_MODEL_STATE_KEYS:
                card_metadata.pop(k, None)

        if body is None:
            card_metadata["generation_mode"] = "deterministic_fallback"
            body = basket_outline(
                basket_items,
                context_snippets,
                prior_context_summary,
                empty_text="Basket is empty. Add context before drafting.",
                bare_item_line="- Draft against {label}",
            )
        else:
            card_metadata["generation_mode"] = "model"

        intended_target = sanitize_untrusted_identifier(
            raw_intended_target(card_metadata), prefix="doc", fallback="new_document"
        )
        card_metadata["action_run_id"] = action_run_id
        card_metadata["source_run_id"] = source_run_id
        card_metadata["intended_target"] = intended_target
        card_metadata["target_document_id"] = intended_target

        card_id = f"draft-{uuid.uuid4()}"
        card = WorkflowCard(
            id=card_id,
            card_type="draft",
            title="Draft From Basket",
            body=body,
            metadata=card_metadata,
            actions=materialize_card_actions(
                {"actions": [{"id": "save_to_project", "label": "Save draft", "payload": {"card_id": card_id}}]}
            ),
        )
        self._record_audit(
            name="proposal.draft_created",
            metadata={
                "proposal_id": card.id,
                "action_run_id": action_run_id,
                "source_run_id": source_run_id,
                "item_count": len(basket_items),
                "intended_target": intended_target,
                **context_policy,
            },
        )
        return card

    def revise_selection(
        self,
        *,
        document_id: str,
        original_text: str,
        proposed_text: str,
        target_range: tuple[int, int],
        prompt: str | None = None,
        instruction: str | None = None,
        context_snippets: dict[str, list[str]] | None = None,
        metadata: dict[str, object] | None = None,
    ) -> tuple[PatchProposal, str]:
        if not isinstance(document_id, str):
            raise TypeError("document_id must be a string")
        if not document_id.strip():
            raise ValueError("document_id cannot be empty or whitespace only")
        if "\x00" in document_id:
            raise ValueError("document_id cannot contain null bytes")
        validate_proposal_text_size(original_text, proposed_text)
        _validate_clean_text(original_text, "original_text")
        _validate_clean_text(proposed_text, "proposed_text")
        if prompt is not None and not isinstance(prompt, str):
            raise TypeError("prompt must be a string")
        if instruction is not None:
            _validate_clean_text(instruction, "instruction")
            if not instruction.strip():
                raise ValueError("instruction cannot be empty or whitespace only")
        if not isinstance(target_range, tuple) or len(target_range) != 2:
            raise TypeError("target_range must be a tuple of two integers")
        start, end = target_range
        if not isinstance(start, int) or not isinstance(end, int) or isinstance(start, bool) or isinstance(end, bool):
            raise TypeError("target_range elements must be integers")
        if start < 0:
            raise ValueError("target_range start index cannot be negative")
        if end < start:
            raise ValueError("target_range end index cannot be less than start index")
        validate_context_snippets(context_snippets)
        validate_caller_metadata(metadata)
        if metadata is not None and "context_snippets" in metadata:
            validate_context_snippets(metadata["context_snippets"], allow_envelopes=True)

        raw_instruction = (
            instruction
            or prompt
            or (metadata or {}).get("instruction")
            or (metadata or {}).get("prompt")
        )
        if raw_instruction and isinstance(raw_instruction, str) and raw_instruction.strip():
            effective_instruction = raw_instruction.strip()
        else:
            effective_instruction = proposed_text

        patch_meta: dict[str, object] = caller_metadata(metadata)
        extracted_snippets = _usable_context_snippets(patch_meta.pop("context_snippets", None))
        # A selection has no basket items to classify its snippets by, so the
        # caller passes only the snippets the profile lets the adapter see; what
        # this service itself withholds is a selection of a transcript document
        # (refused before dispatch below).
        active_snippets = dict(context_snippets) if context_snippets is not None else extracted_snippets

        action_run_id, source_run_id = resolve_run_ids(patch_meta, "rewrite")
        patch_meta[PatchMetadataKey.ACTION_RUN_ID] = action_run_id
        patch_meta[PatchMetadataKey.SOURCE_RUN_ID] = source_run_id

        model = self._model_configuration
        adapter = model.adapter
        remote_capable = not enforces_confidentiality(model.confidentiality_profile)
        adapter_metadata = _sanitize_model_adapter_metadata(patch_meta, remote_capable=remote_capable)
        if remote_capable:
            references = _remote_context_references(active_snippets)
            active_snippets = {references[item_id]: snippets for item_id, snippets in active_snippets.items()}
        adapter_metadata["action_run_id"] = action_run_id
        adapter_metadata["source_run_id"] = source_run_id

        model_dispatched = False
        model_outcome = "not_dispatched"
        if adapter is not None:
            model.enforce_adapter_policy()
            if (
                remote_capable
                and is_transcript_document_path(document_id)
                and (
                    callable(getattr(adapter, "generate_revision", None))
                    or callable(adapter)
                )
            ):
                # The selection is transcript text, and under this profile the
                # adapter is not held to this device: refuse before dispatch
                # instead of sending it.
                raise PermissionError(
                    "Non-confidential profile withholds transcript text from the model adapter"
                )
            model_dispatched = True
            gen_res = None
            try:
                if hasattr(adapter, "generate_revision") and callable(getattr(adapter, "generate_revision")):
                    gen_res = adapter.generate_revision(
                        original_text=original_text,
                        context_snippets=active_snippets,
                        instruction=effective_instruction,
                        metadata=adapter_metadata,
                    )
                elif callable(adapter):
                    gen_res = _dispatch_callable_adapter(
                        adapter,
                        original_text=original_text,
                        context_snippets=active_snippets,
                        instruction=effective_instruction,
                        metadata=adapter_metadata,
                    )
                else:
                    model_dispatched = False
            except Exception as exc:
                gen_res = None
                model_outcome = "error"
                patch_meta["model_error"] = _sanitize_model_error(exc)

            if model_dispatched:
                reply_text, model_outcome, source_run_id = self._record_model_reply(
                    gen_res,
                    patch_meta,
                    adapter=adapter,
                    model_outcome=model_outcome,
                    source_run_id=source_run_id,
                    action_run_id=action_run_id,
                )
                if reply_text is not None:
                    proposed_text = reply_text

        patch_meta["model_dispatched"] = model_dispatched
        patch_meta["model_outcome"] = model_outcome
        if model_outcome == "success":
            patch_meta["generation_mode"] = "model"
        else:
            patch_meta["generation_mode"] = "manual_fallback"
            patch_meta.pop(PatchMetadataKey.PRODUCING_MODEL_ID, None)
            patch_meta.pop("producing_provider", None)
            patch_meta.pop("producing_runtime", None)

        if not model_dispatched:
            for k in _MODEL_STATE_METADATA_KEYS - ALWAYS_STATED_MODEL_STATE_KEYS:
                patch_meta.pop(k, None)

        intended_target = sanitize_untrusted_identifier(
            raw_intended_target(patch_meta), prefix="doc", fallback=document_id
        )
        patch_meta[PatchMetadataKey.ACTION_RUN_ID] = action_run_id
        patch_meta[PatchMetadataKey.SOURCE_RUN_ID] = source_run_id
        patch_meta["target_document_id"] = document_id
        patch_meta["intended_target"] = intended_target

        patch = self._patches.create_patch(
            target_document_id=document_id,
            original_text=original_text,
            proposed_text=proposed_text,
            target_range=target_range,
            metadata=patch_meta,
        )
        preview = self._drafting.propose_diff(original_text, proposed_text)
        created_audit_meta = {
            "proposal_id": patch.patch_id,
            "target_document_id": document_id,
            "intended_target": intended_target,
            "action_run_id": action_run_id,
            "source_run_id": source_run_id,
            "target_range": list(target_range),
            "affected_segments": [{"start": target_range[0], "end": target_range[1]}],
        }
        for key in AUDITED_PROVENANCE_KEYS:
            if key in patch.metadata:
                created_audit_meta[key] = patch.metadata[key]
        self._record_audit(
            name="proposal.rewrite_created",
            metadata=created_audit_meta,
        )
        return patch, preview
