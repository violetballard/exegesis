from __future__ import annotations

import uuid
from datetime import datetime, timezone

from typing import Callable, Literal

from exegesis_engine.audit.event_log import AuditLog
from exegesis_engine.audit.payload_sanitizer import sanitize_untrusted_identifier
from exegesis_engine.patches.patch_model import AUDITED_PROVENANCE_KEYS, PatchMetadataKey, PatchProposal


def apply_block_insertion(content: str, text: str, start: int, end: int) -> str:
    """Frame a section-body insertion without changing the producing output."""
    text = text.strip("\n")
    if not text:
        return content
    line_end = max(0, start - 1)
    line_start = content.rfind("\n", 0, line_end) + 1
    prefix = "\n" if start > 0 and content[line_start:line_end].strip().startswith("#") else ""
    suffix = "\n\n" if end < len(content) and not content[end:].startswith("\n") else "\n"
    tail = content[end:] if start == end else content[end:].lstrip("\n")
    return f"{content[:start]}{prefix}{text}{suffix}{tail}"


def _canonical_source_run_id(
    metadata: dict[str, object] | None,
    fallback_id: str | None = None,
    keys: tuple[str, ...] = (PatchMetadataKey.SOURCE_RUN_ID, "run_id"),
) -> str | None:
    if metadata and isinstance(metadata, dict):
        for key in keys:
            val = metadata.get(key)
            if val is not None:
                sanitized = sanitize_untrusted_identifier(val, prefix="run")
                if sanitized is not None:
                    return sanitized
    if fallback_id is not None:
        sanitized = sanitize_untrusted_identifier(fallback_id, prefix="run")
        if sanitized is not None:
            return sanitized
    return None


PatchContentProblem = Literal["invalid_target_range", "text_mismatch", "empty_block_insert"]

_CONTENT_PROBLEM_MESSAGES: dict[str, str] = {
    "invalid_target_range": "patch target range is invalid for current content",
    "text_mismatch": "patch original text does not match current document content",
    "empty_block_insert": "patch block insertion has no text to replace its target range",
}

# Fields that only a decision (applied or rejected) carries.
_DECISION_AUDIT_KEYS = (PatchMetadataKey.CALLER_RUN_ID, PatchMetadataKey.RESULTING_VERSION_ID)


def patch_content_problem(
    current_content: str, patch: PatchProposal, *, casefold: bool = False
) -> PatchContentProblem | None:
    """Return why the patch cannot be applied to the content, or None when it can."""
    start, end = patch.target_range
    if start < 0 or end < start or end > len(current_content):
        return "invalid_target_range"
    current_target = current_content[start:end]
    if casefold:
        if current_target.casefold() != patch.original_text.casefold():
            return "text_mismatch"
    elif current_target != patch.original_text:
        return "text_mismatch"
    if patch.block_insert and start != end and not patch.proposed_text.strip("\n"):
        # The framing would leave the replaced range in place, so applying the
        # patch must not be recorded as a change it never made.
        return "empty_block_insert"
    return None


def patch_result_content(current_content: str, patch: PatchProposal) -> str:
    """Return the content after the patch; the caller has checked it applies."""
    start, end = patch.target_range
    if patch.block_insert:
        return apply_block_insertion(current_content, patch.proposed_text, start, end)
    return f"{current_content[:start]}{patch.proposed_text}{current_content[end:]}"


def _target_audit_fields(patch: PatchProposal) -> dict[str, object]:
    start, end = patch.target_range
    return {"target_range": [start, end], "affected_segments": [{"start": start, "end": end}]}


def _provenance_audit_fields(patch: PatchProposal, *, decision: bool) -> dict[str, object]:
    """Collect the proposal's provenance for an audit event, omitting unknown values."""
    provenance = patch.provenance
    fields: dict[str, object] = {}
    for key in AUDITED_PROVENANCE_KEYS:
        value = getattr(provenance, key)
        if value is not None:
            fields[key] = value
    action_run_id = _canonical_source_run_id(patch.metadata, keys=(PatchMetadataKey.ACTION_RUN_ID,))
    if action_run_id is not None:
        fields[PatchMetadataKey.ACTION_RUN_ID] = action_run_id
    if decision:
        for key in _DECISION_AUDIT_KEYS:
            value = getattr(provenance, key)
            if value is not None:
                fields[key] = value
    return fields


class PatchService:
    def __init__(
        self,
        audit_log: AuditLog | None = None,
        audit_sink: Callable[[str, dict[str, object] | None], None] | None = None,
        document_resolver: Callable[[str], str | None] | None = None,
    ) -> None:
        self._audit = audit_log
        self._audit_sink = audit_sink
        self._document_resolver = document_resolver

    @property
    def audit_log(self) -> AuditLog | None:
        return self._audit

    @audit_log.setter
    def audit_log(self, audit_log: AuditLog | None) -> None:
        self._audit = audit_log

    @property
    def audit_sink(self) -> Callable[[str, dict[str, object] | None], None] | None:
        return self._audit_sink

    @audit_sink.setter
    def audit_sink(self, audit_sink: Callable[[str, dict[str, object] | None], None] | None) -> None:
        self._audit_sink = audit_sink

    @property
    def document_resolver(self) -> Callable[[str], str | None] | None:
        return self._document_resolver

    @document_resolver.setter
    def document_resolver(self, resolver: Callable[[str], str | None] | None) -> None:
        self._document_resolver = resolver

    def _record_audit(self, name: str, metadata: dict[str, object] | None = None) -> None:
        if self._audit_sink is not None:
            self._audit_sink(name, metadata)
        elif self._audit is not None:
            self._audit.record(name=name, metadata=metadata)

    def _record_failure(self, name: str, patch: PatchProposal, reason: str) -> None:
        self._record_audit(
            name=name,
            metadata={
                "patch_id": patch.patch_id,
                "target_document_id": patch.target_document_id,
                "reason": reason,
                "outcome": "failed",
            },
        )

    def _record_decision(self, name: str, patch: PatchProposal, decision: str, actor: str | None) -> None:
        effective_actor = actor.strip() if (isinstance(actor, str) and actor.strip()) else "user"
        metadata: dict[str, object] = {
            "patch_id": patch.patch_id,
            "target_document_id": patch.target_document_id,
            "actor": effective_actor,
            "decision_maker": effective_actor,
            "outcome": decision,
            "decision": decision,
            **_target_audit_fields(patch),
            PatchMetadataKey.SOURCE_RUN_ID: _canonical_source_run_id(patch.metadata),
        }
        metadata.update(_provenance_audit_fields(patch, decision=True))
        self._record_audit(name=name, metadata=metadata)

    def create_patch(
        self,
        *,
        target_document_id: str,
        original_text: str,
        proposed_text: str,
        target_range: tuple[int, int] | None = None,
        metadata: dict[str, object] | None = None,
    ) -> PatchProposal:
        if not isinstance(target_document_id, str):
            raise TypeError("target_document_id must be a string")
        if not target_document_id:
            raise ValueError("target_document_id cannot be empty")
        if not isinstance(original_text, str):
            raise TypeError("original_text must be a string")
        if not isinstance(proposed_text, str):
            raise TypeError("proposed_text must be a string")

        if target_range is not None:
            if not isinstance(target_range, tuple) or len(target_range) != 2:
                raise TypeError("target_range must be a tuple of two integers")
            start, end = target_range
            if not isinstance(start, int) or not isinstance(end, int):
                raise TypeError("target_range elements must be integers")
            if start < 0:
                raise ValueError("target_range start index cannot be negative")
            if end < start:
                raise ValueError("target_range end index cannot be less than start index")
        else:
            start, end = 0, len(original_text)

        if metadata is not None:
            if not isinstance(metadata, dict):
                raise TypeError("metadata must be a dictionary")
            for key in metadata:
                if not isinstance(key, str):
                    raise TypeError("metadata keys must be string types")
        patch_metadata = dict(metadata or {})
        if "created_at" not in patch_metadata:
            patch_metadata["created_at"] = datetime.now(timezone.utc).isoformat()

        patch = PatchProposal(
            patch_id=f"patch-{uuid.uuid4()}",
            target_document_id=target_document_id,
            target_range=(start, end),
            original_text=original_text,
            proposed_text=proposed_text,
            metadata=patch_metadata,
        )
        created_audit: dict[str, object] = {
            "patch_id": patch.patch_id,
            "target_document_id": patch.target_document_id,
            PatchMetadataKey.SOURCE_RUN_ID: _canonical_source_run_id(patch_metadata),
            **_target_audit_fields(patch),
        }
        created_audit.update(_provenance_audit_fields(patch, decision=False))
        self._record_audit(
            name="patch.created",
            metadata=created_audit,
        )
        return patch

    def record_applied(self, patch: PatchProposal, actor: str | None = None) -> None:
        """Record a patch.applied audit event with current patch metadata."""
        self._record_decision("patch.applied", patch, "accepted", actor)

    def apply(
        self,
        current_content: str,
        patch: PatchProposal,
        audit: bool = True,
        record_applied: bool = True,
        actor: str | None = None,
    ) -> str:
        if not isinstance(current_content, str):
            raise TypeError("current_content must be a string")
        if not isinstance(patch, PatchProposal):
            raise TypeError("patch must be a PatchProposal instance")
        if not self.validate_proposal(patch, audit=audit):
            if audit:
                self._record_failure("patch.apply_failed", patch, "invalid_proposal")
            raise ValueError("patch proposal is invalid")
        problem = patch_content_problem(current_content, patch)
        if problem is not None:
            if audit:
                self._record_failure("patch.apply_failed", patch, problem)
            raise ValueError(_CONTENT_PROBLEM_MESSAGES[problem])
        result = patch_result_content(current_content, patch)
        if audit and record_applied:
            self.record_applied(patch, actor=actor)
        return result

    def preview_content(
        self, current_content: str, patch: PatchProposal, *, casefold: bool = False
    ) -> str | None:
        """Return the content apply would produce, or None, without recording anything."""
        if not isinstance(current_content, str):
            raise TypeError("current_content must be a string")
        if not self.validate_proposal(patch, audit=False):
            return None
        if patch_content_problem(current_content, patch, casefold=casefold) is not None:
            return None
        return patch_result_content(current_content, patch)

    def reject(self, patch: PatchProposal, actor: str | None = None) -> PatchProposal:
        """Reject a proposed patch, retaining the proposal metadata for audit logging."""
        if not isinstance(patch, PatchProposal):
            raise TypeError("patch must be a PatchProposal instance")
        if not self.validate_proposal(patch):
            self._record_failure("patch.reject_failed", patch, "invalid_proposal")
            raise ValueError("patch proposal is invalid")
        self._record_decision("patch.rejected", patch, "rejected", actor)
        return patch

    def validate_proposal(self, patch: PatchProposal, audit: bool = True) -> bool:
        """Validate structural integrity of a patch proposal for audit logging."""
        if not isinstance(patch, PatchProposal):
            raise TypeError("patch must be a PatchProposal instance")
        start, end = patch.target_range
        is_valid = (
            start >= 0
            and end >= start
            and bool(patch.patch_id)
            and bool(patch.target_document_id)
        )
        if audit:
            self._record_audit(
                name="patch.validate_proposal",
                metadata={
                    "patch_id": patch.patch_id,
                    "target_document_id": patch.target_document_id,
                    "valid": is_valid,
                },
            )
        return is_valid

    def is_noop(self, patch: PatchProposal) -> bool:
        """Return whether applying the patch would leave the replacement unchanged."""
        if not isinstance(patch, PatchProposal):
            raise TypeError("patch must be a PatchProposal instance")
        return patch.original_text == patch.proposed_text

    def can_apply(self, current_content: str, patch: PatchProposal) -> bool:
        """Return whether the patch can be successfully applied to the current content."""
        if not isinstance(current_content, str):
            raise TypeError("current_content must be a string")
        if not isinstance(patch, PatchProposal):
            raise TypeError("patch must be a PatchProposal instance")
        return patch_content_problem(current_content, patch) is None

    def detect_conflict(
        self,
        patch_a: PatchProposal,
        patch_b: PatchProposal,
        *,
        canonicalizer: Callable[[str], str | None] | None = None,
    ) -> bool:
        """Return whether two patch proposals have overlapping target ranges on the same document."""
        if not isinstance(patch_a, PatchProposal):
            raise TypeError("patch_a must be a PatchProposal instance")
        if not isinstance(patch_b, PatchProposal):
            raise TypeError("patch_b must be a PatchProposal instance")
        resolver = canonicalizer if canonicalizer is not None else self._document_resolver
        target_a = patch_a.target_document_id
        target_b = patch_b.target_document_id
        if resolver is not None:
            resolved_a = resolver(target_a)
            if resolved_a:
                target_a = str(resolved_a)
            resolved_b = resolver(target_b)
            if resolved_b:
                target_b = str(resolved_b)
        if target_a != target_b:
            return False
        start_a, end_a = patch_a.target_range
        start_b, end_b = patch_b.target_range
        if start_a == end_a and start_b == end_b:
            return start_a == start_b
        # Boundary insertions can be composed with a replacement, but an
        # insertion strictly inside replaced text cannot be replayed unchanged.
        if start_a == end_a:
            return start_b < start_a < end_b
        if start_b == end_b:
            return start_a < start_b < end_a
        return max(start_a, start_b) < min(end_a, end_b)

    def analyze_patch(self, patch: PatchProposal) -> dict[str, object]:
        """Perform a detailed analysis of the proposed patch changes for provenance and dogfooding."""
        if not isinstance(patch, PatchProposal):
            raise TypeError("patch must be a PatchProposal instance")

        original = patch.original_text
        proposed = patch.proposed_text

        char_removed = len(original)
        char_added = len(proposed)
        char_delta = char_added - char_removed

        orig_words = original.split()
        prop_words = proposed.split()
        word_removed = len(orig_words)
        word_added = len(prop_words)
        word_delta = word_added - word_removed

        orig_lines = original.splitlines()
        prop_lines = proposed.splitlines()
        line_removed = len(orig_lines)
        line_added = len(prop_lines)
        line_delta = line_added - line_removed

        import difflib
        matcher = difflib.SequenceMatcher(None, original, proposed)
        similarity = matcher.ratio()

        is_noop = original == proposed
        is_pure_addition = len(original) == 0 and len(proposed) > 0
        is_pure_deletion = len(proposed) == 0 and len(original) > 0

        return {
            "char_removed": char_removed,
            "char_added": char_added,
            "char_delta": char_delta,
            "word_removed": word_removed,
            "word_added": word_added,
            "word_delta": word_delta,
            "line_removed": line_removed,
            "line_added": line_added,
            "line_delta": line_delta,
            "similarity_ratio": similarity,
            "is_noop": is_noop,
            "is_pure_addition": is_pure_addition,
            "is_pure_deletion": is_pure_deletion,
        }
