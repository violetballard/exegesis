"""The transcript rule and the model context the application service assembles.

Before a workflow sends basket items or a selection to a model, these methods
decide which items it may cite, find the excerpts behind them, and, under the
'standard' confidentiality profile, withhold transcript text from a model that
is not on this device. ``ExegesisAppService`` takes these methods from
``ContextAssemblyMixin`` under their existing names, so its workflows, callers
and tests reach them on the service as before.
"""
from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

from exegesis_engine.api.audit_metadata import (
    _HASHES_AND_COUNTS_ONLY,
    short_text_fingerprint as _short_text_fingerprint,
)
from exegesis_engine.api.durable_basket import _REMOVED_SOURCE_DELETION_STATES
from exegesis_engine.audit.payload_sanitizer import is_sensitive_key
from exegesis_engine.audit.redaction import TRANSCRIPT_OR_UNVERIFIED_SOURCE_REASON
from exegesis_engine.state.models import BasketItem
from exegesis_engine.workflow.metadata_keys import (
    ALLOWED_CONTENT_FREE_BASKET_PAYLOAD_KEYS as _ALLOWED_CONTENT_FREE_BASKET_PAYLOAD_KEYS,
    ALLOWED_CONTENT_FREE_SOURCE_METADATA_KEYS as _ALLOWED_CONTENT_FREE_SOURCE_METADATA_KEYS,
)
from exegesis_engine.workflow.revise_service import (
    basket_item_declares_transcript,
    is_transcript_document_path,
    is_transcript_type,
)

if TYPE_CHECKING:
    from exegesis_engine.storage.project_store import ProjectStore


class ContextAssemblyMixin:
    """Decide what basket context and selection a workflow may hand a model.

    The host class supplies what these methods read: ``state``,
    ``active_confidentiality_profile``, ``_project_store``,
    ``_retrieval_service``, ``_open_trust_db``, ``_store_canonical_label``,
    ``_record_audit_event``, ``_last_context_assembly_policy``, and the
    durable basket's ``_basket_items_available_for_context``,
    ``_basket_item_source_document_id``, ``_document_deletion_state``,
    ``_is_retrieval_promotion_item``, ``_captured_promotion_source_version``,
    ``_manual_basket_capture_text`` and ``_retained_manual_basket_capture``.
    """

    def _refuse_transcript_selection_dispatch(
        self, document_id: str | None, *, opening: ProjectStore | None = None,
    ) -> None:
        """Refuse to hand a selection of a transcript to a model that is not on this device.

        The revise service decides from the id it is handed, and the id of the
        open document need not carry the document's label: a document opened
        from the trash is held under its trash id, which names no category.
        The label the store holds for the document is what places it in one.
        """
        if self.active_confidentiality_profile != "standard" or not isinstance(document_id, str):
            return
        names = [document_id]
        store = self._project_store if opening is None else opening
        if store is not None:
            label = self._store_canonical_label(document_id, opening=opening)
            if label is not None:
                names.append(label)
            if document_id.startswith(".trash/"):
                # A trash id that no longer names a trashed document raises
                # here, and the selection is not sent.
                _path, _content, trash_metadata = store.read_trash_document(document_id)
                names.extend(
                    value
                    for value in (trash_metadata.get("original_id"), trash_metadata.get("internal_id"))
                    if isinstance(value, str)
                )
        for name in names:
            if self._name_is_transcript(name, opening=opening):
                raise PermissionError("Non-confidential profile withholds transcript text from the model adapter")

    def _lookup_hit_source_is_live_in_store(self, hit: Any, *, opening: ProjectStore | None = None) -> bool:
        """Whether the store holds a lookup hit's document as a live one.

        The hit's id is the index's word for its source; only the store can
        vouch for it. An id the store has no row for, a removed document and
        an unreadable store all answer False, so the hit is withheld.
        """
        doc_id = getattr(hit, "doc_id", None)
        store = self._project_store if opening is None else opening
        if not isinstance(doc_id, str) or not doc_id.strip() or store is None:
            return False
        try:
            return self._document_deletion_state(doc_id, opening=opening) == "active"
        except Exception:
            return False

    def _is_transcript_basket_item(self, item: BasketItem, *, opening: ProjectStore | None = None) -> bool:
        """Whether a basket item is a transcript, failing closed under 'standard'.

        The item's own type fields and paths decide first, by the revise
        service's rule. Then the source it names is looked up: the store's
        stored type and label, and the project item of that id. A lookup that
        cannot be read counts as a transcript under 'standard'.
        """
        if basket_item_declares_transcript(item):
            return True
        payload = item.payload or {}
        doc_id = self._basket_item_source_document_id(payload) or payload.get("path") or item.id
        if not isinstance(doc_id, str):
            return False
        fail_closed = self.active_confidentiality_profile == "standard"
        db = self._open_trust_db() if opening is None else opening.db
        if db is not None:
            try:
                if self._stored_document_is_transcript(db, doc_id):
                    return True
            except Exception:
                if fail_closed:
                    return True
        try:
            if self._project_item_is_transcript(self.state.project, doc_id):
                return True
        except Exception:
            if fail_closed:
                return True
        return False

    @staticmethod
    def _stored_document_is_transcript(db: Any, doc_id: str) -> bool:
        """Whether the store holds the document under a transcript type or folder."""
        found = db.get_document_classification(doc_id)
        if not isinstance(found, tuple) or len(found) != 2:
            return False
        stored_type, label = found
        return is_transcript_type(stored_type) or is_transcript_document_path(label)

    @staticmethod
    def _project_item_is_transcript(project: Any, doc_id: str) -> bool:
        """Whether the open project lists the id under a transcript type."""
        for p_item in getattr(project, "project_items", None) or []:
            if getattr(p_item, "id", None) != doc_id:
                continue
            metadata = getattr(p_item, "metadata", {})
            if is_transcript_type(getattr(p_item, "item_type", None)) or is_transcript_type(
                metadata.get("document_type") or metadata.get("item_type")
            ):
                return True
        return False

    def _name_is_transcript(self, name: str, *, opening: ProjectStore | None = None) -> bool:
        """Whether a document id or label alone names a transcript."""
        return self._is_transcript_basket_item(
            BasketItem(id=name, item_type="document", label=name, payload={"document_id": name}),
            opening=opening,
        )

    def _basket_context_items_and_snippets(
        self, *, opening: ProjectStore | None = None,
    ) -> tuple[list[BasketItem], dict[str, list[str]]]:
        """The basket items a workflow may cite, with the excerpts behind them.

        A promotion is context only while its excerpt still resolves.  The
        durable record deliberately withholds excerpt text, so a promotion whose
        source can no longer authenticate it contributes nothing -- and leaving
        it in the cited list made the workflow name it as context anyway and
        then fall back to its opaque promotion label.  A draft that cites
        evidence the user selected while silently omitting it is the failure
        this exists to prevent, so an unresolved promotion is withheld and the
        withholding is recorded.

        Ordinary active sources may be re-queried by label. Removed sources
        instead contribute only an explicitly retained encrypted basket capture.

        ``opening`` is the project opening a registered action admitted; the
        durable basket, source and transcript reads use it. Without one they
        use the service's store.
        """

        context_items = self._basket_items_available_for_context(opening=opening)
        context_snippets = self._gather_basket_snippets(context_items, opening=opening)
        withheld_item_ids = [
            item.id
            for item in context_items
            if self._is_retrieval_promotion_item(item.id, item.payload)
            and not context_snippets.get(item.id)
        ]
        if withheld_item_ids:
            withheld = set(withheld_item_ids)
            self._record_audit_event(
                "retrieval.promotion_withheld_from_context",
                {
                    "basket_item_ids": withheld_item_ids,
                    "reason": "excerpt_unresolved",
                    "cited_basket_item_count": len(context_items) - len(withheld),
                },
            )
            context_items = [item for item in context_items if item.id not in withheld]

        if self.active_confidentiality_profile == "standard":
            context_items = [
                self._sanitize_transcript_basket_item_for_context(item)
                if self._is_transcript_basket_item(item, opening=opening)
                else item
                for item in context_items
            ]

        return context_items, context_snippets

    def _sanitize_transcript_basket_item_for_context(self, item: BasketItem) -> BasketItem:
        raw_payload = item.payload or {}
        sanitized_payload: dict[str, Any] = {}
        for k, v in raw_payload.items():
            if not isinstance(k, str):
                continue
            if k not in _ALLOWED_CONTENT_FREE_BASKET_PAYLOAD_KEYS:
                continue
            if is_sensitive_key(k):
                continue
            if k == "source_metadata" and isinstance(v, dict):
                clean_sm: dict[str, Any] = {}
                for sm_k, sm_v in v.items():
                    if (
                        isinstance(sm_k, str)
                        and sm_k in _ALLOWED_CONTENT_FREE_SOURCE_METADATA_KEYS
                        and not is_sensitive_key(sm_k)
                    ):
                        if isinstance(sm_v, str) and "\x00" not in sm_v:
                            clean_sm[sm_k] = sm_v
                        elif isinstance(sm_v, (int, float, bool)):
                            clean_sm[sm_k] = sm_v
                sanitized_payload["source_metadata"] = clean_sm
            elif isinstance(v, (bool, int, float)):
                sanitized_payload[k] = v
            elif isinstance(v, str) and "\x00" not in v:
                sanitized_payload[k] = v
            elif isinstance(v, (list, tuple)):
                if all(isinstance(x, (str, int)) and not (isinstance(x, str) and "\x00" in x) for x in v):
                    sanitized_payload[k] = list(v)
        sanitized_payload["full_source_item_withheld"] = True
        return BasketItem(
            id=item.id,
            item_type=item.item_type,
            label=item.label,
            payload=sanitized_payload,
        )

    def _gather_basket_snippets(
        self, items: list[BasketItem] | None = None, *, opening: ProjectStore | None = None,
    ) -> dict[str, list[str]]:
        """Collect retrieval excerpts while enforcing transcript context policy.

        Standard/non-confidential model contexts may use non-transcript excerpts,
        but never transcript text or excerpts. The policy decision is recorded
        separately from the excerpts so durable provenance remains content-free.

        ``items`` is the eligible list the caller already resolved; resolving it
        here refreshes durable lifecycle truth exactly once either way.
        """
        basket_items = items if items is not None else self._basket_items_available_for_context(opening=opening)
        if not basket_items:
            self._last_context_assembly_policy = {
                "confidentiality_profile": self.active_confidentiality_profile,
                "full_source_items_withheld": False,
                "withheld_source_item_count": 0,
                "provider_lock": "local_only" if self.active_confidentiality_profile == "confidential" else "none",
                "local_full_transcript_permitted": self.active_confidentiality_profile == "confidential",
            }
            # A basket whose items were all withheld assembles no context, but
            # the decision still happened: record it rather than let a dropped
            # basket look like a basket that was never populated.
            self._record_audit_event(
                "workflow.context_assembly_policy_enforced",
                {
                    "redaction_policy": _HASHES_AND_COUNTS_ONLY,
                    **self._last_context_assembly_policy,
                    "basket_item_count": 0,
                    "total_basket_item_count": len(self.state.basket.items),
                    "included_basket_item_count": 0,
                },
            )
            return {}
        if self._retrieval_service is None and any(
            (self.active_confidentiality_profile != "standard" or not self._is_transcript_basket_item(item, opening=opening))
            and not (item.payload.get("lifecycle_status") in _REMOVED_SOURCE_DELETION_STATES
                     and self._retained_manual_basket_capture(item, opening=opening) is not None)
            for item in basket_items
        ):
            self._record_audit_event(
                "retrieval.basket_context_failed",
                {
                    "reason": "retrieval_service_unavailable",
                    "basket_item_count": len(basket_items),
                    "total_basket_item_count": len(self.state.basket.items),
                },
            )
            raise RuntimeError("retrieval service unavailable for basket context")
        from exegesis_engine.retrieval import RetrievalConstraints, RetrievalQuery
        snippets: dict[str, list[str]] = {}
        for item in basket_items:
            if self.active_confidentiality_profile == "standard" and self._is_transcript_basket_item(item, opening=opening):
                continue
            try:
                if not self._is_retrieval_promotion_item(item.id, item.payload) and item.payload.get("lifecycle_status") in _REMOVED_SOURCE_DELETION_STATES:
                    capture = self._retained_manual_basket_capture(item, opening=opening)
                    text = self._manual_basket_capture_text(capture) if capture is not None else None
                    if text is not None:
                        snippets[item.id] = [text]
                elif self._is_retrieval_promotion_item(item.id, item.payload):
                    excerpt = self._resolve_promotion_basket_excerpt(item, opening=opening)
                    if excerpt:
                        snippets[item.id] = [excerpt]
                elif item.label:
                    result = self._retrieval_service.retrieve_auto(
                        RetrievalQuery(
                            query_text=item.label,
                            scope="vault",
                            intent="lookup",
                            constraints=RetrievalConstraints(max_results=2),
                            confidentiality_profile=self.active_confidentiality_profile,
                        )
                    )
                    # A hit is context only when the store holds its document
                    # as a live one: the encrypted store is the only source of
                    # project content, and an id the index reports for text the
                    # store never held (a stale cache entry, another writer)
                    # cannot be checked for being a transcript.
                    hits = [h for h in result.hits if self._lookup_hit_source_is_live_in_store(h, opening=opening)]
                    if self.active_confidentiality_profile == "standard":
                        hits = [h for h in hits if not self._is_transcript_basket_item(BasketItem(
                            id=h.doc_id, item_type="excerpt", label=h.doc_id,
                            payload={**(h.provenance if isinstance(getattr(h, "provenance", None), dict) else {}), "source_document_id": h.doc_id},
                        ), opening=opening)]
                    if len(hits) != len(result.hits):
                        self._record_audit_event(
                            "retrieval.excerpts_withheld",
                            {
                                "reason": TRANSCRIPT_OR_UNVERIFIED_SOURCE_REASON,
                                "withheld_count": len(result.hits) - len(hits),
                            },
                        )
                    excerpts = [h.excerpt_text for h in hits if h.excerpt_text]
                    if excerpts:
                        snippets[item.id] = excerpts
                else:
                    self._record_audit_event(
                        "retrieval.basket_item_skipped",
                        {
                            "item_id": item.id,
                            "reason": "empty_label",
                        },
                    )
            except Exception as exc:
                self._record_audit_event(
                    "retrieval.basket_context_failed",
                    {
                        "item_id": item.id,
                        "item_label_fingerprint": _short_text_fingerprint(item.label) if item.label else None,
                        "error": exc,
                    },
                )
                raise RuntimeError(f"retrieval failed while gathering basket context for {item.id}") from exc
        withheld_transcript_item_count = 0
        if self.active_confidentiality_profile == "standard":
            withheld_transcript_item_count = sum(
                1
                for item in basket_items
                if self._is_transcript_basket_item(item, opening=opening)
            )
        self._last_context_assembly_policy = {
            "confidentiality_profile": self.active_confidentiality_profile,
            "full_source_items_withheld": withheld_transcript_item_count > 0,
            "withheld_source_item_count": withheld_transcript_item_count,
            "provider_lock": "local_only" if self.active_confidentiality_profile == "confidential" else "none",
            "local_full_transcript_permitted": self.active_confidentiality_profile == "confidential",
        }
        self._record_audit_event(
            "workflow.context_assembly_policy_enforced",
            {
                "redaction_policy": _HASHES_AND_COUNTS_ONLY,
                **self._last_context_assembly_policy,
                "basket_item_count": len(basket_items),
                "total_basket_item_count": len(self.state.basket.items),
                "included_basket_item_count": len(snippets),
            },
        )
        return snippets

    def _resolve_promotion_basket_excerpt(
        self,
        item: BasketItem,
        *,
        opening: ProjectStore | None = None,
    ) -> str | None:
        """Resolve a durable promotion from its verified saved version.

        An unresolvable excerpt is withheld and audited so other context can
        still be used. Under the standard profile, transcript excerpts are
        withheld before their source is read.
        """

        from exegesis_engine.retrieval.service import canonicalize_span

        if (
            self.active_confidentiality_profile == "standard"
            and self._is_transcript_basket_item(item, opening=opening)
        ):
            self._record_promotion_excerpt_unresolved(
                item.id, "standard_profile_source_withheld"
            )
            return None

        payload = item.payload
        expected_text_hash = payload.get("excerpt_text_hash")
        if not isinstance(expected_text_hash, str) or not expected_text_hash.strip():
            self._record_promotion_excerpt_unresolved(item.id, "missing_text_hash")
            return None

        if opening is None and self._project_store is None:
            # In-memory-only services have no durable source to check.
            for candidate_key in ("excerpt_text", "snippet"):
                val = payload.get(candidate_key)
                if isinstance(val, str) and val.strip():
                    if hashlib.sha256(val.encode("utf-8")).hexdigest() == expected_text_hash:
                        return val

        if not self._basket_item_source_document_id(payload):
            self._record_promotion_excerpt_unresolved(item.id, "missing_source_document")
            return None
        try:
            captured = self._captured_promotion_source_version(payload, opening=opening)
        except Exception:
            captured = None
        doc_content = captured.get("content") if captured is not None else None
        if captured is None or not isinstance(doc_content, str):
            self._record_promotion_excerpt_unresolved(item.id, "source_unreadable")
            return None

        def hash_matches(candidate: str) -> bool:
            return hashlib.sha256(candidate.encode("utf-8")).hexdigest() == expected_text_hash

        def resolved(text: str) -> str:
            self._record_audit_event(
                "retrieval.promotion_excerpt_resolved_from_captured_version",
                {
                    "item_id": item.id,
                    "document_id": captured.get("document_id"),
                    "version_id": captured.get("version_id"),
                    "captured_version_is_latest": captured.get("is_latest"),
                },
            )
            return text

        span_out_of_range = False
        span = canonicalize_span(payload.get("span"))
        char_range = span.get("char_range") if span is not None else None
        if isinstance(char_range, dict):
            start = char_range.get("start")
            end = char_range.get("end")
            if (
                isinstance(start, int)
                and isinstance(end, int)
                and not isinstance(start, bool)
                and not isinstance(end, bool)
            ):
                span_out_of_range = not 0 <= start < end <= len(doc_content)
                if not span_out_of_range:
                    candidate = doc_content[start:end]
                    if hash_matches(candidate):
                        return resolved(candidate)

        if hash_matches(doc_content):
            return resolved(doc_content)
        self._record_promotion_excerpt_unresolved(
            item.id, "span_out_of_range" if span_out_of_range else "hash_mismatch"
        )
        return None

    def _record_promotion_excerpt_unresolved(self, item_id: str, reason: str) -> None:
        """Name why one promoted excerpt resolved to no text.

        Withholding is the safe outcome, so this is not an error path; it is the
        record that distinguishes an excerpt withheld because its source changed
        from one that was never promoted at all.
        """

        self._record_audit_event(
            "retrieval.promotion_excerpt_unresolved",
            {"item_id": item_id, "reason": reason},
        )
