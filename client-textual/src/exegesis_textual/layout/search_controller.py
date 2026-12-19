"""Notebook search: query execution, hit anchoring and batch basket admission of results."""

from __future__ import annotations

import re

from exegesis_textual.engine_adapter import SearchDisplay, rendering_search_hits
from exegesis_textual.panes.document_pane import DocumentPane, fixture_is_transcript
from exegesis_textual.workflow.status import basket_processed_label
from exegesis_textual.workflow.workflow_pane import WorkflowPane

_RELATED_SEARCH_LIMIT = 3
_SEARCH_FTS_PREFIXES = (
    "force-exact-only", "literal-phrase-only", "exact-phrase-only", "force-literal-only",
    "force-fts-only", "exact-phrase", "literal-phrase", "force-literal", "literal-first",
    "force-exact", "exact-first", "exact-only", "fts-first", "force-fts", "fts-only",
    "literal-only", "literal", "keyword", "exact", "fts",
)
_STRICT_SEARCH_PREFIXES = frozenset(
    ("exact", "exact-only", "exact-phrase", "exact-phrase-only", "force-exact", "force-exact-only",
     "literal", "literal-only", "literal-phrase", "literal-phrase-only", "force-literal", "force-literal-only")
)


def _search_term_preview(content: str, passage: tuple[int, int], match: tuple[int, int]) -> str:
    """Keep the verified term visible in the search card's short preview."""
    start = max(passage[0], match[0] - 40)
    end = min(passage[1], match[1] + 120)
    preview = " ".join(content[start:end].split())
    return f"{'…' if start > passage[0] else ''}{preview}{'…' if end < passage[1] else ''}"


def _search_query_term(query: str, exact_only: bool) -> tuple[str, bool]:
    """Strip a retrieval-mode prefix such as ``exact:`` and report whether it forces literal matches."""
    prefix, _, remainder = query.partition(":")
    if prefix.casefold() in _SEARCH_FTS_PREFIXES:
        return remainder.strip(), exact_only or prefix.casefold() in _STRICT_SEARCH_PREFIXES
    return query, exact_only


class SearchControllerMixin:
    @staticmethod
    def _search_source_slug(slug: str, location: str, slug_by_id: dict[str, str]) -> str:
        # Saved cards retain store locations; their session-local tab IDs may be reused.
        return slug_by_id.get(location, "") if location else slug

    async def _verify_search_result_source(self, document_slug: str, source_location: str, source_version_id: str) -> tuple[str, str | None]:
        self._save_dirty_documents()
        adapter, root = self._engine_adapter, self._project_root
        slug = self._search_source_slug(document_slug, source_location,
                                       {doc_id: key for key, doc_id in self._document_id_by_slug.items()})
        if slug in getattr(self, "_dirty_document_slugs", ()):
            return slug, "Save the source document and search again before opening this result."
        source_label = self._document_id_by_slug.get(slug)
        opening = adapter.current_project_opening
        if not source_label or opening is None:
            return slug, "This search source is no longer available. Run the search again before opening it."
        error = None
        try:
            heads = await self._trust_io(adapter.read_search_source_heads, opening, (source_label,))
        except Exception:
            heads = {}
            error = "This search source could not be verified. Nothing was opened. Search again."
        if (adapter is not self._engine_adapter or root != self._project_root
                or opening is not adapter.current_project_opening):
            return slug, "Project changed. Search again before opening results."
        if error:
            return slug, error
        head = heads.get(source_label) if self._document_id_by_slug.get(slug) == source_label else None
        if head is None:
            return slug, "This search source is no longer available. Run the search again before opening it."
        if source_version_id and head[0] != source_version_id:
            return slug, "This search result is from an older document version. Run the search again before opening it."
        return slug, None

    async def on_workflow_pane_search_result_selected(self, message: WorkflowPane.SearchResultSelected) -> None:
        slug, error = await self._verify_search_result_source(
            message.document_slug, message.source_location, message.source_version_id,
        )
        if error:
            self.query_one(WorkflowPane).set_status(error)
            self._set_status(error)
            return
        document_pane = self.query_one(DocumentPane)
        self._navigating_search_result = True
        try:
            payload = {"document_slug": slug}
            if message.match_range is not None:
                payload.update(start=message.match_range[0], end=message.match_range[1])
            result = await self.dispatch_app_action("open_search_result", payload, source="button")
        finally:
            self._navigating_search_result = False
        if result.status != "completed":
            self._set_status(result.message)
            return
        self._sync_save_controls()
        active = document_pane.active_document
        status = f"Opened search result: {message.document_title}."
        if message.match_range is not None:
            status += " Selection is ready to add to the basket."
        self._set_status(status)
        self._show_document_subject(active, refresh_notebook_context=False)

    async def on_workflow_pane_search_result_add_to_basket_requested(self, message: WorkflowPane.SearchResultAddToBasketRequested) -> None:
        await self._add_search_result_material(
            ((message.document_slug, message.match_range, message.source_version_id, message.source_location),), excerpt=message.excerpt,
        )

    async def on_workflow_pane_search_results_add_to_basket_requested(self, message: WorkflowPane.SearchResultsAddToBasketRequested) -> None:
        await self._add_search_result_material(message.requests, excerpt=message.excerpt)

    async def _add_search_result_material(self, requests, *, excerpt: bool) -> None:
        from exegesis_textual.layout.modals import TranscriptWarningModal
        self._save_dirty_documents()
        adapter, root = self._engine_adapter, self._project_root
        opening = adapter.current_project_opening
        def status(text, label=""):
            self.query_one(WorkflowPane).set_status(text, label=label)
            self._set_status(text)
        if opening is None or not requests:
            status("No available search results to add.", label="No results to add")
            return
        # Preflight the whole batch before admission, using the immutable source
        # version and passage range, not the editor's unrelated current selection.
        slug_by_id = {doc_id: slug for slug, doc_id in self._document_id_by_slug.items()}
        unique = tuple(dict.fromkeys(
            (self._search_source_slug(slug, location, slug_by_id), tuple(span) if excerpt and span is not None else None, version)
            for slug, span, version, location in requests
        ))
        source_labels = {slug: self._document_id_by_slug.get(slug) for slug, _, _ in unique}
        try:
            heads = await self._trust_io(
                adapter.read_search_source_heads, opening, tuple(label for label in source_labels.values() if label),
                include_content=excerpt,
            )
        except Exception:
            status("Search sources could not be verified. Nothing was added. Search again.", label="Source verification failed")
            return
        if (adapter is not self._engine_adapter or root != self._project_root
                or opening is not adapter.current_project_opening):
            status("Project changed. Search again before adding results.", label="Project changed: search again")
            return
        for slug, span, version in unique:
            source_label = source_labels[slug]
            fixture = self.document_registry.get(slug)
            head = heads.get(source_label) if source_label and self._document_id_by_slug.get(slug) == source_label else None
            if head is None or fixture is None:
                status("A search source is no longer available. Search again before adding it.",
                       label="Source unavailable: search again")
                return
            current_version, content = head
            if not current_version or (version and current_version != version):
                status("A search result is from an older document version. Search again before adding it.",
                       label="Source changed: search again")
                return
            if excerpt and (not version or content is None or span is None or len(span) != 2
                            or any(type(value) is not int for value in span)
                            or not 0 <= span[0] < span[1] <= len(content) or fixture.content != content):
                status("A search passage has no current verified range. Search again before adding it.",
                       label="Passage changed: search again")
                return
        if not self._current_project_is_confidential() and any(
            fixture_is_transcript(self.document_registry[slug]) for slug, _, _ in unique
        ):
            text = "Operation denied: Transcript documents and excerpts require a confidential local model. Anonymize and save excerpts in a memo or summary first. Nothing was added."
            status(text)
            self.push_screen(TranscriptWarningModal(message=text))
            return
        added = 0
        try:
            # Only these two synchronous registry handlers belong in this
            # transaction; neither dispatch awaits worker IO or another dialog.
            with adapter.basket_admission_transaction():
                for slug, span, _ in unique:
                    payload = {"document": slug}
                    if excerpt:
                        payload.update(start=span[0], end=span[1], excerpt=self.document_registry[slug].content[span[0]:span[1]])
                    result = await self.dispatch_app_action("add_excerpt_to_basket" if excerpt else "add_document_to_basket",
                                                            payload, source="button", confirmed=True)
                    if result.status != "completed":
                        raise RuntimeError("Basket batch admission failed.")
                    added += 1
        except Exception:
            self._refresh_basket_from_engine()
            self._show_document_subject(self.query_one(DocumentPane).active_document, refresh_notebook_context=False)
            status("Basket changes could not be saved. The previous basket was restored; nothing from this batch was added.", label="Basket save failed; unchanged")
            return
        status(f"Processed {added} {'excerpt(s)' if excerpt else 'document(s)'} for the basket; existing items are not duplicated.",
               label=basket_processed_label(added, "excerpt" if excerpt else "document"))

    async def shell_search_documents(self, query: str, *, exact_only: bool = False) -> list[dict[str, object]]:
        query = query.strip()
        term, exact_only = _search_query_term(query, exact_only)
        if not term:
            return []
        adapter = self._engine_adapter
        with rendering_search_hits():
            retrieved = await self._trust_io(adapter.search_documents, f"exact-only: {term}" if exact_only else query)
        if adapter is not self._engine_adapter:
            return []
        pattern = re.compile(r"(?<!\w)" + re.escape(term) + r"(?!\w)", re.IGNORECASE)
        by_document = {}
        slug_by_id = {document_id: slug for slug, document_id in self._document_id_by_slug.items()}
        for hit in retrieved.hits:
            slug = slug_by_id.get(hit.doc_id)
            fixture = self.document_registry.get(slug)
            if fixture is None:
                continue
            char_range = hit.span.get("char_range")
            start, end = (char_range.get("start"), char_range.get("end")) if isinstance(char_range, dict) else (hit.span.get("char_start"), hit.span.get("char_end"))
            anchored = type(start) is int and type(end) is int and 0 <= start < end <= len(fixture.content)
            if hit.source_strategy == "vector" and (not anchored or fixture.content[start:end] != hit.excerpt_text):
                continue
            # Use the document for word boundaries, but only admit matches inside the verified passage.
            literal_ranges = [match.span() for match in pattern.finditer(fixture.content, start, min(end + 1, len(fixture.content)))
                              if match.end() <= end] if anchored else []
            if exact_only and not literal_ranges:
                continue
            kind = "term" if literal_ranges else "related"
            snippet = _search_term_preview(fixture.content, (start, end), literal_ranges[0]) if literal_ranges else (hit.excerpt_text or "")
            existing = by_document.get(hit.doc_id)
            if existing is None or (kind == "term" and existing["match_kind"] == "related"):
                existing = {"document_slug": slug, "title": fixture.title, "document_type": fixture.document_type,
                            "snippet": snippet, "match_kind": kind, "token_count": self._estimate_tokens(fixture.content),
                            "location": hit.doc_id, "match_range": None, "matches": [], "provenance": dict(hit.provenance),
                            "source_version_id": str(hit.provenance.get("doc_version") or ""),
                            "result_fingerprint": retrieved.result_fingerprint}
                by_document[hit.doc_id] = existing
            if kind != existing["match_kind"] or not anchored:
                continue
            ranges = literal_ranges or [(start, end)]
            seen = {match["match_range"] for match in existing["matches"]}
            existing["matches"].extend(
                {
                    "snippet": _search_term_preview(fixture.content, (start, end), offsets) if literal_ranges else snippet,
                    "match_range": offsets,
                    "excerpt_range": (start, end),
                }
                for offsets in ranges if offsets not in seen
            )
        term_hits = [item for item in by_document.values() if item["match_kind"] == "term"]
        related = [item for item in by_document.values() if item["match_kind"] == "related"]
        if isinstance(retrieved, SearchDisplay):
            keyword_prefix, resolution = retrieved.search_mode
        else:
            diagnostics = getattr(retrieved, "diagnostics", {})
            keyword_prefix = diagnostics.get("fts_only_request_prefix")
            resolution = diagnostics.get("retrieval_resolution")
        if keyword_prefix:
            self.notify("Keyword search requested. Semantic search was skipped.")
        elif resolution in {"fts_only", "hybrid_fts_fallback"}:
            self.notify("Keyword search used because semantic search was unavailable.", severity="warning")
        return term_hits + related[:_RELATED_SEARCH_LIMIT]
