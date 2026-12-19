"""The instruction messages of the application service.

An instruction message is the text a researcher gave an action, stored once
in the project's trust store under an id that model runs, proposals and audit
records name. A model request is bound to one such message before the model
is called, and an action that calls no model still records the message it
acted on. ``ExegesisAppService`` takes these methods from
``InstructionMessageMixin`` under their existing names, so its actions,
callers and tests reach them on the service as before.
"""
from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from exegesis_engine.api.app_service_support import (
    _CANONICAL_ACTION_INSTRUCTIONS,
    _caller_instruction_text,
    _instruction_link_origin,
)
from exegesis_engine.api.mutation_checkpoint import _DEFAULT_SESSION_ID, _current_request_id_var
from exegesis_engine.api.mutation_lock import holding_mutation_lock as _holding_mutation_lock
from exegesis_engine.storage._instruction_identity import (
    canonical_model_instruction_id,
    display_model_instruction_id,
)

if TYPE_CHECKING:
    from exegesis_engine.storage.project_store import ProjectStore
    from exegesis_engine.storage.sqlite_store import TrustStoreDB


_INSTRUCTION_REFERENCE_KEYS = ("instruction_message_id", "notebook_message_id", "message_id")


@dataclass(frozen=True)
class PreparedDraftInstruction:
    """The canonical instruction and any durable binding for one Draft request."""

    text: str
    reference: dict[str, str]
    dispatch_binding: tuple[str, dict[str, str]] | None


def _is_notebook_request_source(source: object) -> bool:
    """Whether a request source is the Notebook, for linking its instruction.

    Both the model-dispatch path and the path without a dispatch ask this.
    'notebook' is the only source the Notebook sends.
    """
    return source == "notebook"


class InstructionMessageMixin:
    """Record, look up and canonicalize the instruction messages of a project,
    and bind a model request to the message it dispatches.

    The host class supplies what these methods read: ``state``,
    ``_current_action_trace``, ``_open_trust_db``, ``_require_trust_db``,
    ``_register_instruction_with_active_checkpoints``,
    ``_record_audit_event``, ``_stable_mapping_digest`` and the
    ``_mutation_lock`` that ``record_instruction_message`` takes.
    """

    @_holding_mutation_lock
    def record_instruction_message(
        self,
        instruction: str,
        *,
        instruction_message_id: str | None = None,
        origin: str = "app_action",
        session_id: str | None = None,
        conversation_id: str | None = None,
        message_version: int | str | None = None,
        metadata: dict[str, Any] | None = None,
        opening: ProjectStore | None = None,
    ) -> str:
        """Record a researcher instruction using the active action or a registered write.

        A registered action passes its opening, and the instruction is written there.
        """
        fields = {
            "instruction": instruction,
            "instruction_message_id": instruction_message_id,
            "origin": origin,
            "session_id": session_id,
            "conversation_id": conversation_id,
            "message_version": message_version,
            "metadata": metadata,
        }
        if opening is not None:
            return self._persist_instruction_message(**fields, opening=opening)
        # A workflow may already own a rollback checkpoint for the write.
        if self._action_trace_stack_var.get() or self._operation_active_checkpoints():
            return self._persist_instruction_message(**fields)
        self._require_trust_db()
        return self._execute_action(
            "record_instruction_message",
            fields,
            "record",
            source="user_ui" if origin == "notebook" else "system",
        )

    def _persist_instruction_message(
        self,
        instruction: str,
        *,
        instruction_message_id: str | None = None,
        origin: str = "app_action",
        session_id: str | None = None,
        conversation_id: str | None = None,
        message_version: int | str | None = None,
        metadata: dict[str, Any] | None = None,
        opening: ProjectStore | None = None,
    ) -> str:
        if not isinstance(instruction, str) or not instruction.strip():
            raise ValueError("instruction must be a non-empty string")
        if "\x00" in instruction:
            raise ValueError("instruction must not contain null characters")
        instruction = instruction.strip()
        if origin not in ("app_action", "notebook"):
            raise ValueError("origin must be 'app_action' or 'notebook'")
        db = opening.db if opening is not None else self._require_trust_db()

        inst_id = instruction_message_id or f"inst-{origin.replace('_', '-')}-{uuid.uuid4().hex[:12]}"
        if not isinstance(inst_id, str) or not inst_id.strip():
            raise ValueError("instruction_message_id must be a non-empty string")
        inst_id = inst_id.strip()
        inst_digest = hashlib.sha256(instruction.encode("utf-8")).hexdigest()
        eff_session_id = session_id or _DEFAULT_SESSION_ID
        eff_conversation_id = conversation_id or eff_session_id
        eff_message_version = str(message_version) if message_version is not None else "v1"
        existing = db.get_instruction_message(inst_id)
        if existing is not None:
            existing_digest = str(existing.get("message_hash") or "")
            if existing_digest.startswith("sha256:"):
                existing_digest = existing_digest[7:]
            if (
                existing.get("instruction_text") == instruction
                and existing_digest == inst_digest
            ):
                return inst_id
            raise ValueError(
                f"Instruction message '{inst_id}' already exists with different content/digest"
            )

        persisted_metadata = dict(metadata or {})
        persisted_metadata.setdefault("conversation_id", str(eff_conversation_id))
        if origin == "notebook":
            db.link_instruction_message(
                instruction_message_id=inst_id,
                session_id=str(eff_session_id),
                metadata=persisted_metadata,
                instruction_text=instruction,
                message_version=eff_message_version,
            )
        else:
            db.record_action_instruction(
                action_id=str(persisted_metadata.get("action") or "__unbound__"),
                instruction_message_id=inst_id,
                session_id=str(eff_session_id),
                metadata=persisted_metadata,
                instruction_text=instruction,
                message_version=eff_message_version,
            )

        stored = db.get_instruction_message(inst_id)
        if stored is None:
            raise RuntimeError("Failed to persist canonical instruction message")
        self._register_instruction_with_active_checkpoints(inst_id)
        self._record_audit_event(
            f"instruction.{origin}.recorded",
            {
                "instruction_message_id": inst_id,
                "instruction_digest": inst_digest,
                "instruction_char_count": len(instruction),
                "origin": origin,
                "session_id": eff_session_id,
                "conversation_id": eff_conversation_id,
                "message_version": eff_message_version,
            },
        )
        return inst_id

    _canonical_model_instruction_id = staticmethod(canonical_model_instruction_id)
    _display_model_instruction_id = staticmethod(display_model_instruction_id)

    def _instruction_record_from_store(
        self,
        stored: dict[str, Any],
        *,
        requested_id: str | None = None,
        project_db: TrustStoreDB | None = None,
    ) -> dict[str, Any]:
        message_hash = str(stored.get("message_hash") or "")
        digest = message_hash[7:] if message_hash.startswith("sha256:") else message_hash
        metadata: dict[str, Any] = {}
        db = project_db if project_db is not None else self._open_trust_db()
        if db is not None:
            try:
                link = db.get_instruction_link(
                    str(stored["instruction_message_id"])
                )
                if isinstance(link, dict) and isinstance(link.get("metadata"), dict):
                    metadata = dict(link["metadata"])
            except Exception:
                metadata = {}
        session_id = str(stored.get("session_id") or _DEFAULT_SESSION_ID)
        return {
            "instruction_message_id": requested_id or stored["instruction_message_id"],
            "instruction": stored.get("instruction_text"),
            "instruction_text": stored.get("instruction_text"),
            "instruction_digest": digest,
            "instruction_char_count": len(str(stored.get("instruction_text") or "")),
            "message_hash": message_hash,
            "origin": stored.get("origin"),
            "action_id": stored.get("action_id"),
            "status": stored.get("status"),
            "session_id": session_id,
            "conversation_id": metadata.get("conversation_id", session_id),
            "message_version": stored.get("message_version"),
            "created_at": stored.get("created_at"),
            "tombstoned_at": stored.get("tombstoned_at"),
            "metadata": metadata,
        }

    def get_instruction_message(self, instruction_message_id: str) -> dict[str, Any] | None:
        """The instruction message the store holds under this id, or None.

        Read from the store on every call and kept nowhere in the service, so
        a long session holds no instruction text it once looked up, and a
        message tombstoned since is reported with its current status. The
        store's own lookup also answers for the paired display/canonical form
        of an app-action id; the record names the id as the caller sent it.
        """
        if not instruction_message_id:
            return None
        db = self._open_trust_db()
        if db is not None:
            # A store fault propagates: answering None would read as "no such
            # instruction" to a caller deciding whether a reference is valid.
            stored = db.get_instruction_message(
                instruction_message_id
            )
            if stored is not None:
                return self._instruction_record_from_store(
                    stored,
                    requested_id=instruction_message_id,
                )
        return None

    def _referenced_instruction_message_id(
        self, *mappings: object, project_db: TrustStoreDB | None = None,
    ) -> str | None:
        """Resolve supplied reference fields without letting one hide another."""
        references: list[str] = []
        for metadata in mappings:
            if not isinstance(metadata, dict):
                continue
            for key in _INSTRUCTION_REFERENCE_KEYS:
                value = metadata.get(key)
                if value is None:
                    continue
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{key} must be a non-empty string")
                reference = value.strip()
                if reference not in references:
                    references.append(reference)
        if len(references) <= 1:
            return next(iter(references), None)

        db = project_db if project_db is not None else self._require_trust_db()
        canonical_ids = set()
        for reference in references:
            stored = db.get_instruction_message(reference)
            if stored is None:
                raise ValueError("Supplied instruction message references do not identify one existing message")
            canonical_ids.add(stored["instruction_message_id"])
        if len(canonical_ids) != 1:
            raise ValueError("Conflicting instruction message references")
        return canonical_ids.pop()

    def _prepare_plan_instruction(
        self,
        project_db: TrustStoreDB,
        *,
        prompt: str | None,
        instruction: str | None,
        metadata: dict[str, object] | None,
        prior_context_summary: str | None,
    ) -> tuple[str, str]:
        """Bind Plan on the admitted project and return its canonical ID and text."""
        raw_text = _caller_instruction_text(instruction, prompt, metadata)
        reference = self._referenced_instruction_message_id(metadata, project_db=project_db)
        if reference is not None:
            # Text selection needs only the stored message. Canonical binding below
            # checks the current record and reads its linked metadata.
            stored = project_db.get_instruction_message(reference)
            if stored is None:
                raise ValueError(f"Referenced instruction message '{reference}' does not exist")
            stored_text = stored.get("instruction_text")
            if not raw_text:
                raw_text = stored_text
            elif stored_text and stored_text != str(raw_text).strip():
                raise ValueError(
                    f"Instruction message '{reference}' already exists with different content/digest"
                )

        if not raw_text or not str(raw_text).strip():
            summary = str(prior_context_summary).strip() if prior_context_summary else ""
            raw_text = summary or "Plan from context basket."
        record = self._canonicalize_instruction_message(
            instruction_text=str(raw_text).strip(),
            user_metadata=metadata,
            action_name="plan_from_basket",
            project_db=project_db,
        )
        return record["instruction_message_id"], record["instruction_text"]

    def _canonicalize_instruction_message(
        self,
        *,
        instruction_text: str,
        user_metadata: dict[str, Any] | None,
        action_name: str,
        project_db: TrustStoreDB | None = None,
    ) -> dict[str, Any]:
        if not isinstance(instruction_text, str):
            raise TypeError(f"instruction_text must be a str, got {type(instruction_text).__name__}")
        user_meta = user_metadata or {}
        notebook = _is_notebook_request_source(self._current_action_trace.get("source"))
        origin = "app_action"
        raw_inst_id = self._referenced_instruction_message_id(user_meta, project_db=project_db)
        session_id = (
            user_meta.get("session_id")
            or (self.state.project.sessions[0].id if self.state.project.sessions else _DEFAULT_SESSION_ID)
        )
        conversation_id = (
            user_meta.get("conversation_id")
            or user_meta.get("session_id")
            or str(session_id)
        )
        message_version = (
            user_meta.get("message_version")
            or user_meta.get("version")
            or "v1"
        )
        inst_digest = hashlib.sha256(instruction_text.encode("utf-8")).hexdigest()
        inst_char_count = len(instruction_text)

        inst_id = None
        if notebook or raw_inst_id is not None:
            db = project_db if project_db is not None else self._require_trust_db()
            if notebook:
                _, stored = self._bind_named_model_instruction(
                    db, raw_instruction_id=raw_inst_id,
                    raw_session_id=user_meta.get("session_id"), instruction_text=instruction_text,
                    require_notebook=True,
                )
            else:
                stored = db.get_instruction_message(raw_inst_id)
            existing = (
                self._instruction_record_from_store(stored, project_db=project_db)
                if stored is not None else None
            )
            if existing is not None:
                if existing.get("status") != "active":
                    raise ValueError(
                        f"Referenced instruction message '{raw_inst_id}' is a tombstoned instruction"
                    )
                existing_digest = existing.get("instruction_digest")
                existing_text = existing.get("instruction")
                if (existing_digest and existing_digest != inst_digest) or (
                    existing_text is not None and existing_text != instruction_text
                ):
                    raise ValueError(
                        f"Instruction message '{raw_inst_id}' already exists with different content/digest"
                    )
                inst_id = existing["instruction_message_id"]
                session_id = existing.get("session_id") or session_id
                conversation_id = existing.get("conversation_id") or conversation_id
                message_version = existing.get("message_version") or message_version
                inst_digest = existing.get("instruction_digest") or inst_digest
                inst_char_count = existing.get("instruction_char_count") or inst_char_count
                origin = existing.get("origin") or origin
                if existing_text:
                    instruction_text = existing_text
            else:
                raise ValueError(f"Referenced instruction message '{raw_inst_id}' does not exist")
        else:
            inst_id = self.record_instruction_message(
                instruction_text,
                origin=origin,
                session_id=str(session_id),
                conversation_id=str(conversation_id),
                message_version=str(message_version),
                metadata={"action": action_name},
            )

        return {
            "instruction_message_id": inst_id,
            "instruction_digest": inst_digest,
            "instruction_char_count": inst_char_count,
            "origin": origin,
            "session_id": str(session_id),
            "conversation_id": str(conversation_id),
            "message_version": str(message_version),
            "instruction_text": instruction_text,
        }

    def _model_request_instruction_reference(
        self,
        *,
        action: str,
        request_id: str,
        request: dict[str, object] | None,
        instruction_text: str | None = None,
        instruction_metadata: dict[str, object] | None = None,
        before_binding: Callable[[], None] | None = None,
    ) -> tuple[dict[str, str], str]:
        """Bind a model request to one immutable durable instruction record.

        Returns the reference metadata plus the exact canonical instruction text
        that record holds, so a caller can dispatch that same value without
        re-reading the encrypted store.
        """
        project_db = self._open_trust_db()
        if project_db is None:
            raise RuntimeError(
                "Model request provenance requires an open encrypted project store"
            )

        request_data = request if isinstance(request, dict) else {}
        nested_metadata = request_data.get("metadata")
        metadata_data = nested_metadata if isinstance(nested_metadata, dict) else {}

        if instruction_metadata is None:
            raw_instruction_id = self._referenced_instruction_message_id(request_data, metadata_data)
            raw_session_id = request_data.get("session_id")
            if raw_session_id is None:
                raw_session_id = metadata_data.get("session_id")
        else:
            raw_instruction_id = self._referenced_instruction_message_id(instruction_metadata)
            raw_session_id = instruction_metadata.get("session_id")
        if instruction_text is not None:
            if not isinstance(instruction_text, str) or not instruction_text.strip():
                raise ValueError("instruction_text must be a non-empty string")
            instruction_text = instruction_text.strip()

        notebook = _is_notebook_request_source(self._current_action_trace.get("source"))
        if notebook or raw_instruction_id is not None:
            link, message = self._bind_named_model_instruction(
                project_db,
                raw_instruction_id=raw_instruction_id,
                raw_session_id=raw_session_id,
                instruction_text=instruction_text,
                require_notebook=notebook,
            )
            instruction_message_id = str(message["instruction_message_id"])
            canonical_instruction_text = str(message["instruction_text"])
            canonical_session_id = str(message["session_id"])
        else:
            (
                link,
                instruction_message_id,
                canonical_instruction_text,
                canonical_session_id,
            ) = self._record_model_dispatch_instruction(
                project_db,
                action=action,
                request_id=request_id,
                request_data=request_data,
                raw_session_id=raw_session_id,
                instruction_text=instruction_text,
            )

        if before_binding is not None:
            before_binding()

        # Recording the binding revalidates the canonical message against this
        # link inside one store transaction, so a freshly written AppAction
        # record needs no second read to prove it landed intact.
        expected_origin = _instruction_link_origin(link)
        model_request_record = project_db.record_model_request_instruction_binding(
            request_id=request_id,
            action_id=action,
            instruction_message_id=instruction_message_id,
        )

        reference = {
            "model_request_record_id": str(
                model_request_record["model_request_record_id"]
            ),
            "instruction_message_id": instruction_message_id,
            "instruction_event_id": str(link["event_id"]),
            "instruction_event_type": str(link["event_type"]),
            "instruction_session_id": canonical_session_id,
            "instruction_message_version": str(link["message_version"]),
            "instruction_message_hash": str(link["message_hash"]),
            "instruction_origin": expected_origin,
        }
        return reference, canonical_instruction_text

    def _bind_named_model_instruction(
        self,
        project_db: Any,
        *,
        raw_instruction_id: object,
        raw_session_id: object,
        instruction_text: str | None,
        require_notebook: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Resolve the instruction message a model request names.

        Returns its history link and active message. Caller text, when given,
        must be the message's own text.
        """
        if require_notebook and raw_instruction_id is None:
            raise ValueError("Notebook actions require an existing instruction message reference")
        if require_notebook and raw_session_id is None:
            raise ValueError("Notebook actions require the instruction message's session_id")
        if not isinstance(raw_instruction_id, str) or not raw_instruction_id.strip():
            raise ValueError(
                "instruction_message_id must be a non-empty string"
            )
        clean_raw_id = raw_instruction_id.strip()
        instruction_message_id = clean_raw_id
        link = project_db.get_instruction_link(clean_raw_id)
        if link is None:
            canonical_id = self._canonical_model_instruction_id(clean_raw_id)
            if canonical_id != clean_raw_id:
                link = project_db.get_instruction_link(canonical_id)
                if link is not None:
                    instruction_message_id = canonical_id
        if link is None:
            display_id = self._display_model_instruction_id(clean_raw_id)
            if display_id != clean_raw_id:
                link = project_db.get_instruction_link(display_id)
                if link is not None:
                    instruction_message_id = display_id
        if link is None:
            raise ValueError(
                "Model request instruction_message_id must reference an "
                "existing immutable instruction record; referenced instruction "
                "message does not exist"
            )
        if raw_session_id is not None:
            if not isinstance(raw_session_id, str) or not raw_session_id.strip():
                raise ValueError("session_id must be a non-empty string")
            if not project_db.instruction_link_session_matches(
                link.get("session_id"), raw_session_id.strip()
            ):
                raise ValueError(
                    "Model request session_id conflicts with its immutable "
                    "instruction record"
                )
        message = project_db.get_instruction_message(instruction_message_id)
        if message is None and instruction_message_id != clean_raw_id:
            message = project_db.get_instruction_message(clean_raw_id)
        if message is None:
            raise ValueError(
                "Model request instruction_message_id must resolve to an "
                "actual canonical encrypted instruction message"
            )
        if message["status"] != "active":
            raise ValueError(
                "Model request cannot dispatch from a tombstoned instruction message"
            )
        if require_notebook and message["origin"] != "notebook":
            raise ValueError("Notebook actions require a user instruction recorded in the Notebook")
        if instruction_text is not None and message["instruction_text"] != instruction_text:
            raise ValueError(
                "Model request instruction text conflicts with its canonical "
                "encrypted instruction message; instruction message already "
                "exists with different content/digest"
            )
        if (
            not project_db.instruction_link_session_matches(
                link["session_id"], message["session_id"]
            )
            or not (
                message["message_version"] == link["message_version"]
                or project_db.instruction_link_version_matches(
                    link["message_version"], message["message_version"]
                )
            )
            or message["message_hash"] != link["message_hash"]
            or message["origin"] != _instruction_link_origin(link)
        ):
            raise ValueError(
                "Canonical instruction message conflicts with its immutable "
                "history link"
            )
        return link, message

    def _record_model_dispatch_instruction(
        self,
        project_db: Any,
        *,
        action: str,
        request_id: str,
        request_data: dict[str, object],
        raw_session_id: object,
        instruction_text: str | None,
    ) -> tuple[dict[str, Any], str, str, str]:
        """Write the instruction of a model request that names no message.

        Returns the new history link, its id, its text and its session.
        """
        # The caller supplied no instruction of its own, so the action is
        # the whole instruction and its canonical description is what a
        # reader must be able to reopen.
        if instruction_text is None:
            instruction_text = _CANONICAL_ACTION_INSTRUCTIONS.get(
                action,
                f"Model dispatch for {action}",
            )
        trace = self._current_action_trace
        action_id = str(trace.get("action_id") or action)
        session_id = (
            raw_session_id.strip()
            if isinstance(raw_session_id, str) and raw_session_id.strip()
            else _DEFAULT_SESSION_ID
        )
        request_digest = self._stable_mapping_digest(request_data)
        instruction_hash = "sha256:" + hashlib.sha256(
            instruction_text.encode("utf-8")
        ).hexdigest()
        # A single request id can cover several dispatches (nested actions
        # share the outer request context), so the payload digest is part of
        # the identity.  Retrying the same dispatch stays idempotent; a
        # different dispatch gets its own immutable record instead of
        # colliding with one already written under this action.
        identity_source = (
            f"{action_id}\x00{request_id}\x00{request_digest}\x00{instruction_hash}"
        )
        instruction_identity = hashlib.sha256(
            identity_source.encode("utf-8")
        ).hexdigest()
        instruction_metadata = {
            "request_id": request_id,
            "request_digest": request_digest,
        }
        instruction_message_id = "app-action-instruction-" + instruction_identity
        project_db.record_action_instruction(
            action_id=action_id,
            instruction_message_id=instruction_message_id,
            session_id=session_id,
            metadata=instruction_metadata,
            instruction_text=instruction_text,
            message_hash=instruction_hash,
            message_version="1",
        )
        link = project_db.get_instruction_link(instruction_message_id)
        if link is None:
            raise RuntimeError(
                "Failed to persist canonical AppAction instruction record"
            )
        # The store verifies that the hash matches the exact text it records.
        return link, instruction_message_id, instruction_text, session_id

    @staticmethod
    def _caller_dispatch_instruction(
        metadata: dict[str, object] | None,
        proposed_text: str | None = None,
        *,
        prompt: str | None = None,
        instruction: str | None = None,
    ) -> str | None:
        """Return the displayable instruction the caller asked the model to act on.

        A caller instruction wins over the seed text the model is asked to work
        from.  ``None`` means there is no displayable caller instruction: either
        the caller supplied neither, so the action itself is the whole
        instruction, or the caller named an ``instruction_message_id`` without
        instruction text, in which case the seed text is not taken as the
        instruction and the named message is what the dispatch uses.
        """
        raw_instruction = _caller_instruction_text(instruction, prompt, metadata)
        if isinstance(raw_instruction, str) and raw_instruction.strip():
            return raw_instruction.strip()
        if isinstance(metadata, dict) and any(
            metadata.get(key) is not None for key in _INSTRUCTION_REFERENCE_KEYS
        ):
            return None
        if isinstance(proposed_text, str) and proposed_text.strip():
            return proposed_text.strip()
        return None

    def _prepare_basket_draft_instruction(
        self,
        *,
        request: dict[str, object],
        metadata: dict[str, object] | None,
        has_model_adapter: bool,
        prompt: str | None,
        instruction: str | None,
    ) -> PreparedDraftInstruction:
        """Prepare the instruction the admitted Draft will use for generation."""
        if has_model_adapter:
            reference, text, request_id = self._prepare_model_instruction_before_dispatch(
                action="draft_from_basket",
                request=request,
                instruction_metadata=metadata,
                instruction_text=self._caller_dispatch_instruction(
                    metadata, prompt=prompt, instruction=instruction,
                ),
            )
            return PreparedDraftInstruction(text, reference, (request_id, dict(reference)))

        reference, text = self._prepare_instruction_without_dispatch(
            action="draft_from_basket",
            request=request,
            metadata=metadata,
            prompt=prompt,
            instruction=instruction,
            fallback_instruction=(
                self.state.workflow.compacted_context_summary or "Draft from context basket."
            ),
        )
        return PreparedDraftInstruction(text, reference, None)

    def _prepare_model_instruction_before_dispatch(
        self,
        *,
        action: str,
        request: dict[str, object],
        instruction_text: str | None,
        instruction_metadata: dict[str, object] | None,
        before_binding: Callable[[], None] | None = None,
    ) -> tuple[dict[str, str], str, str]:
        """Persist one immutable instruction and bind the model request to it.

        Returns the reference, the exact dispatch text and the request id the
        binding was recorded under. The provenance of the action reuses the
        reference and the request id, so the request is bound once, here,
        before the model is called. A prerequisite passed as before_binding
        runs after verifying the instruction and before writing the binding.
        """
        trace = self._current_action_trace
        request_id = str(
            trace.get("request_id")
            or _current_request_id_var.get()
            or str(uuid.uuid4())
        )
        reference, effective_instruction = self._model_request_instruction_reference(
            action=action,
            request_id=request_id,
            request=request,
            instruction_text=instruction_text,
            instruction_metadata=instruction_metadata,
            before_binding=before_binding,
        )
        request.update(reference)
        self._register_instruction_with_active_checkpoints(
            reference["instruction_message_id"]
        )
        self.get_instruction_message(reference["instruction_message_id"])
        return reference, effective_instruction, request_id

    def _prepare_instruction_without_dispatch(
        self,
        *,
        action: str,
        request: dict[str, object],
        metadata: dict[str, object] | None,
        fallback_instruction: str,
        proposed_text: str | None = None,
        prompt: str | None = None,
        instruction: str | None = None,
    ) -> tuple[dict[str, str], str]:
        """Retain canonical instruction lineage when no model is dispatched."""
        caller_instruction = self._caller_dispatch_instruction(
            metadata,
            proposed_text,
            prompt=prompt,
            instruction=instruction,
        )
        raw_instruction_id = self._referenced_instruction_message_id(metadata)
        if caller_instruction is None and raw_instruction_id is not None:
            existing_instruction = self.get_instruction_message(
                str(raw_instruction_id)
            )
            if existing_instruction is None:
                raise ValueError(
                    f"Referenced instruction message '{raw_instruction_id}' does not exist"
                )
            stored_instruction = existing_instruction.get("instruction")
            if not isinstance(stored_instruction, str) or not stored_instruction.strip():
                raise ValueError(
                    f"Referenced instruction message '{raw_instruction_id}' "
                    "does not contain canonical instruction text"
                )
            caller_instruction = stored_instruction
        instruction_info = self._canonicalize_instruction_message(
            instruction_text=caller_instruction or fallback_instruction,
            user_metadata=metadata,
            action_name=action,
        )
        instruction_message_id = str(instruction_info["instruction_message_id"])
        effective_instruction = str(instruction_info["instruction_text"])
        reference = {"instruction_message_id": instruction_message_id}
        request.update(reference)
        return reference, effective_instruction
