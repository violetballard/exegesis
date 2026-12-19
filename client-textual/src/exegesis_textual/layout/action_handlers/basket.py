"""Basket admission and removal actions.

A basket add from an explicit human command is its own approval; a model
request reaches these helpers only after the dispatcher has checked that the
confirmed card still names the reviewed source (``_basket_source``).
"""

from __future__ import annotations

import hashlib
import re

from exegesis_engine.api import is_model_or_provider_source, is_trusted_confirmation_source
from exegesis_textual.actions.registry import AppActionResult
from exegesis_textual.layout.action_handlers.core import ActionCall, handles
from exegesis_textual.layout.modals import TranscriptWarningModal
from exegesis_textual.panes.document_pane import DocumentPane, fixture_is_transcript


class BasketActionsMixin:
    @classmethod
    def _payload_requests_basket_excerpt(cls, payload: dict[str, object]) -> bool:
        if any(
            payload.get(key) not in (None, "")
            for key in (
                "excerpt",
                "selected_text",
                "selection",
                "text",
                "snippet",
                "quote",
                "passage",
                "source_excerpt",
                "start",
                "end",
            )
        ):
            return True
        raw_range = payload.get("match_range") or payload.get("range")
        return isinstance(raw_range, (list, tuple)) and len(raw_range) >= 2

    def _dispatch_add_document_to_basket_from_payload(
        self,
        payload: dict[str, object],
        *,
        confirmed: bool,
        source: str,
        confirmation_source: str | None,
    ) -> AppActionResult:
        if self._payload_requests_basket_excerpt(payload):
            return self._dispatch_add_excerpt_to_basket_from_payload(
                payload,
                confirmed=confirmed,
                source=source,
                confirmation_source=confirmation_source,
            )
        slug = self._find_project_document_slug(
            payload.get("document")
            or payload.get("document_slug")
            or payload.get("document_title")
            or payload.get("source_document")
            or payload.get("source_document_slug")
            or payload.get("source_title")
            or payload.get("title")
            or payload.get("location")
        )
        if slug is None or slug not in self._document_id_by_slug:
            return AppActionResult("failed", "Add document needs a project document.")
        fixture = self.document_registry.get(slug)
        if fixture is None:
            return AppActionResult("failed", "Add document source is no longer available.")
        if fixture_is_transcript(fixture) and not self._current_project_is_confidential():
            return AppActionResult(
                "refused",
                "Transcripts and transcript excerpts require a confidential local model. Anonymize and save excerpts in a memo or summary first.",
                status_label="Transcript admission denied",
            )
        if confirmed and is_model_or_provider_source(source):
            # The engine admits a model's whole-document item only with its saved text, so save the text first.
            self._save_dirty_documents({slug})
            if slug in self._dirty_document_slugs:
                return AppActionResult(
                    "refused", f"Save {fixture.title} before adding it to the basket from the Notebook.",
                    status_label="Save the document first",
                )
        with self._engine_adapter.confirmation_context(
            confirmed, source, confirmation_source or source
        ):
            if not self._add_document_slug_to_basket(slug):
                return AppActionResult("failed", f"Could not add {fixture.title} to the basket.")
        return AppActionResult(
            "completed",
            f"Added document {fixture.title} to the basket.",
            data={"document_slug": slug, "document_title": fixture.title},
            status_label="Document added to basket",
        )

    def _dispatch_add_excerpt_to_basket_from_payload(
        self,
        payload: dict[str, object],
        *,
        confirmed: bool,
        source: str,
        confirmation_source: str | None,
    ) -> AppActionResult:
        document_ref = (
            payload.get("document")
            or payload.get("document_slug")
            or payload.get("document_title")
            or payload.get("source_document")
            or payload.get("source_document_slug")
            or payload.get("source_document_title")
            or payload.get("source_title")
            or payload.get("title")
            or payload.get("location")
        )
        slug = self._find_project_document_slug(document_ref)
        if document_ref and slug is None:
            return AppActionResult("failed", "Add excerpt source is no longer available.")
        if slug is None:
            pane = self.query_one(DocumentPane)
            active_slug = pane.active_document.slug
            if (
                pane.current_selection_snapshot() is not None
                and active_slug in self._document_id_by_slug
                and pane.document_view_status(active_slug) not in {"trashed", "source_deleted"}
            ):
                slug = active_slug
        if slug is None or slug not in self._document_id_by_slug:
            return AppActionResult("failed", "Add excerpt needs a source document for provenance.")
        fixture = self.document_registry.get(slug)
        if fixture is None:
            return AppActionResult("failed", "Add excerpt source is no longer available.")
        if fixture_is_transcript(fixture) and not self._current_project_is_confidential():
            return AppActionResult("refused", "Transcript excerpts require a confidential local model. Anonymize and save them in a memo or summary first.", status_label="Transcript admission denied")

        from_model = is_model_or_provider_source(source)
        excerpt = payload.get("_basket_excerpt") if confirmed and "_basket_source" in payload else None
        if not isinstance(excerpt, tuple):
            excerpt = self._resolve_basket_excerpt(slug, payload, exact=from_model)
        if excerpt is None:
            return AppActionResult("failed", "Add excerpt needs excerpt text or an active text selection.")
        excerpt_text, start, end, provenance_match = excerpt
        if from_model:
            if end <= start:
                return self._unverifiable_excerpt_refusal(fixture)
            # The engine checks a model's excerpt against the saved source, so save the text the card showed.
            self._save_dirty_documents({slug})
            if slug in self._dirty_document_slugs:
                return AppActionResult(
                    "refused", f"Save {fixture.title} before adding a Notebook excerpt from it.",
                    status_label="Save the document first",
                )
        document_id = self._document_id_by_slug.get(slug, fixture.location)
        if end > start:
            item_id = f"excerpt:{document_id}:{start}-{end}"
        else:
            digest = hashlib.sha256(f"{document_id}\0{excerpt_text}".encode("utf-8")).hexdigest()[:16]
            item_id = f"excerpt:{document_id}:provided-{digest}"
        items = self._engine_adapter.add_excerpt_to_basket(
            item_id=item_id,
            label=f"Excerpt from {fixture.title}",
            source_document_id=document_id,
            source_document_type=fixture.document_type,
            selected_text=excerpt_text,
            start=start,
            end=end,
            metadata={
                "source_document_slug": slug,
                "source_title": fixture.title,
                "source_match_status": provenance_match,
                **self._basket_source_metadata(),
            },
            confirm=confirmed,
            source=source,
            confirmation_source=confirmation_source,
        )
        entry = self._sync_basket_from_engine_items(items, selected_item_id=item_id)
        self._set_status(f"Added excerpt from {fixture.title} to the basket.")
        self._show_basket_subject(entry)
        return AppActionResult(
            "completed",
            f"Added excerpt from {fixture.title} to the basket.",
            data={
                "document_slug": slug,
                "document_title": fixture.title,
                "start": start,
                "end": end,
                "source_match_status": provenance_match,
            },
            status_label="Excerpt added to basket",
        )

    @staticmethod
    def _unverifiable_excerpt_refusal(fixture, audit_metadata: dict[str, object] | None = None) -> AppActionResult:
        """A model's excerpt that does not occur in its source is refused, never attributed to it."""
        target = fixture.title
        if fixture.location and fixture.location != target:
            target += f" ({fixture.location})"
        return AppActionResult(
            "refused",
            f"Exegesis did not add this excerpt: the text does not occur exactly in {target}. "
            "Only text quoted exactly from a document can be added as its excerpt. "
            "Select the passage in the document and use Add excerpt, or ask again with the exact wording.",
            audit_metadata=dict(audit_metadata or {}),
            status_label="Excerpt not found in source",
        )

    def _resolve_basket_excerpt(
        self, slug: str, payload: dict[str, object], *, exact: bool = False,
    ) -> tuple[str, int, int, str] | None:
        """The excerpt text and its range in the source, or a rangeless ``provided`` match.

        ``exact`` (model requests) matches the text case-sensitively; a person's
        own text may still match regardless of case or be kept without a range.
        """
        content = self.document_registry[slug].content
        text = str(next((payload[key] for key in (
            "excerpt", "selected_text", "selection", "text", "snippet", "quote", "passage", "source_excerpt",
        ) if payload.get(key)), "")).strip()
        start = self._coerce_dispatch_int(payload.get("start"))
        end = self._coerce_dispatch_int(payload.get("end"))
        raw_range = payload.get("match_range") or payload.get("range")
        if (start is None or end is None) and isinstance(raw_range, (list, tuple)) and len(raw_range) >= 2:
            start = self._coerce_dispatch_int(raw_range[0])
            end = self._coerce_dispatch_int(raw_range[1])
        if start is not None and end is not None and 0 <= start < end <= len(content):
            passage = content[start:end].strip()
            if passage and (not text or text == passage):
                return passage, start, end, "range"
        if text:
            if exact:
                index = content.find(text)
                if index >= 0:
                    return text, index, index + len(text), "matched_text"
            elif (match := re.search(re.escape(text), content, re.IGNORECASE)) is not None:
                return text, match.start(), match.end(), "matched_text"
            return text, 0, 0, "provided"
        pane = self.query_one(DocumentPane)
        if pane.active_document.slug == slug and (selection := pane.current_selection_snapshot()) is not None:
            text = selection.selected_text.strip()
            return (text, selection.start, selection.end, "selection") if text else None
        return None


@handles("add_excerpt_to_basket")
async def _add_excerpt_to_basket(app, call: ActionCall) -> AppActionResult:
    payload = call.payload
    if not payload and not call.from_model:
        app._save_dirty_documents()
        request = app.query_one(DocumentPane).excerpt_request()
        payload = {"document": request.slug, "excerpt": request.excerpt_text, "start": request.start, "end": request.end}
    result = app._dispatch_add_excerpt_to_basket_from_payload(
        payload, confirmed=call.confirmed, source=call.source, confirmation_source=call.confirmation_source
    )
    if result.status == "refused" and is_trusted_confirmation_source(call.source):
        app.push_screen(TranscriptWarningModal())
    return result


@handles("add_document_to_basket")
async def _add_document_to_basket(app, call: ActionCall) -> AppActionResult:
    payload = call.payload
    if not payload and not call.from_model:
        app._save_dirty_documents()
        with app._engine_adapter.confirmation_context(call.confirmed, call.source, call.confirmation_source or call.source):
            if app._add_marked_project_documents_to_basket():
                return AppActionResult("completed", "Adding the marked documents to the basket.")
        payload = {"document": app.query_one(DocumentPane).active_document.slug}
    result = app._dispatch_add_document_to_basket_from_payload(
        payload, confirmed=call.confirmed, source=call.source, confirmation_source=call.confirmation_source
    )
    if result.status == "refused" and is_trusted_confirmation_source(call.source):
        app.push_screen(TranscriptWarningModal())
    return result


@handles("remove_basket_item")
async def _remove_basket_item(app, call: ActionCall) -> AppActionResult:
    with app._engine_adapter.confirmation_context(call.confirmed, call.source, call.confirmation_source or call.source):
        return app._delete_selected_basket_item()
