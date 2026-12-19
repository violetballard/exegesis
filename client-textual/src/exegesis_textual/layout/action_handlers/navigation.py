"""Search, open and focus actions."""

from __future__ import annotations

import inspect

from exegesis_textual.actions.registry import AppActionResult
from exegesis_textual.layout.action_handlers.core import MANUAL_SOURCES, ActionCall, handles, manual_only_refusal
from exegesis_textual.panes.document_pane import DocumentPane
from exegesis_textual.workflow.workflow_pane import HistorySearchEntry, WorkflowPane


@handles("search_documents")
async def _search_documents(app, call: ActionCall) -> AppActionResult:
    query = str(call.payload.get("query") or "").strip()
    if query:
        results = (app.shell_search_documents(query, exact_only=True) if call.payload.get("exact_only") is True
                   else app.shell_search_documents(query))
        if inspect.isawaitable(results):
            results = await results
        terms = [item for item in results if item.get("match_kind") == "term"]
        related = [item for item in results if item.get("match_kind") == "related"]
        summary = "; ".join(
            f"{label}: {len(items)}" + (f" ({', '.join(str(item['title']) for item in items[:3])})" if items else "")
            for label, items in (("Term matches", terms), ("Related results", related))
        )
        return AppActionResult(
            "completed",
            f"Search results — {summary}.",
            data={"query": query, "results": results},
            audit_metadata=call.audit,
            remote_provider_context=f"Search results: {len(terms)} term, {len(related)} related.",
        )
    app.action_terminal_search()
    return AppActionResult("completed", "Search command opened from the notebook composer.")


@handles("open_document")
async def _open_document(app, call: ActionCall) -> AppActionResult:
    document = str(call.payload.get("document") or "").strip()
    if document in app._trash_id_by_slug:
        if call.source not in MANUAL_SOURCES:
            return AppActionResult("refused", "Open retained trash items manually.")
        fixture = app.document_registry.get(document)
        metadata = app._trash_metadata_by_slug.get(document, {})
        source_id = str(metadata.get("internal_id") or metadata.get("original_id") or "").strip()
        if fixture is None or not source_id:
            return AppActionResult("failed", "Trash item is no longer available in this project.")
        document_pane = app.query_one(DocumentPane)
        await document_pane.open_readonly_snapshot(
            slug=document, title=fixture.title, content=fixture.content,
            document_type=fixture.document_type, status="trashed", focus=False,
            source_document_id=source_id,
        )
        app._sync_save_controls()
        app._show_document_subject(fixture)
        return AppActionResult("completed", f"Opened retained {fixture.title}.", data={"document_slug": document, "read_only": True})
    slug = app._find_document_slug(document)
    if slug is None:
        return AppActionResult("failed", f"Document not found: {document or '(blank)'}", status_label="Document not found")
    document_pane = app.query_one(DocumentPane)
    await document_pane.open_document(slug, focus=False)
    app._sync_save_controls()
    app._show_document_subject(app.document_registry[slug])
    return AppActionResult("completed", f"Opened {app.document_registry[slug].title}.", data={"document_slug": slug},
                           remote_provider_context="Opened the requested document.")


@handles("open_search_result")
async def _open_search_result(app, call: ActionCall) -> AppActionResult:
    slug = str(call.payload.get("document_slug") or "").strip()
    start = app._coerce_dispatch_int(call.payload.get("start"))
    end = app._coerce_dispatch_int(call.payload.get("end"))
    match_range = (start, end) if start is not None and end is not None else None
    if call.from_model:
        chat = app.query_one(WorkflowPane).active_chat
        search = next((entry for entry in reversed(chat.history_entries) if isinstance(entry, HistorySearchEntry)), None)
        resolved = search.resolve_result(slug, match_range) if search is not None else None
        if resolved is None:
            return AppActionResult("failed", "Choose a result from the latest search, or search again before opening it.",
                                   remote_provider_context="Use a result reference from the latest Notebook search.")
        result, match_range = resolved
        if not result.source_version_id:
            return AppActionResult("failed", "This search result has no verified version. Run the search again before opening it.")
        slug, error = await app._verify_search_result_source(result.document_slug, result.location, result.source_version_id)
        if error:
            return AppActionResult("failed", error)
        if app.query_one(WorkflowPane).active_chat is not chat:
            return AppActionResult("failed", "Return to the chat with the search results and try again.")
    if slug not in app.document_registry:
        return AppActionResult("failed", f"Search result document is unavailable: {slug or '(blank)'}")
    document_pane = app.query_one(DocumentPane)
    await document_pane.open_document_with_selection(slug, match_range, focus=False)
    app._sync_save_controls()
    app._show_document_subject(app.document_registry[slug], refresh_notebook_context=False)
    return AppActionResult("completed", f"Opened search result in {app.document_registry[slug].title}.",
                           remote_provider_context="Opened the verified result from the latest search.")


@handles("show_context_status")
async def _show_context_status(app, call: ActionCall) -> AppActionResult:
    context = app.shell_chat_context()
    chat = app.query_one(WorkflowPane).active_chat
    entries = app._basket_entries_for_context()
    excerpts = sum(entry.kind == "excerpt" for entry in entries)
    documents = sum(entry.kind == "document" for entry in entries)
    has_selection = bool(context.get("selected_text"))
    selection = "Text selected" if has_selection else "None"
    return AppActionResult(
        "completed",
        f"Context status: {chat.context_available}. Active document: {context.get('document_title', 'current document')}. "
        f"Selection: {selection}. Basket: {excerpts} excerpts, {documents} documents.",
        data={
            "context_available": chat.context_available,
            "document_title": context.get("document_title", ""),
            "document_type": context.get("document_type", ""),
            "has_selection": has_selection,
            "basket_excerpts": excerpts,
            "basket_documents": documents,
        },
        remote_provider_context=f"Context status: {chat.context_available}. Selection: {selection}. "
                                f"Basket: {excerpts} excerpts, {documents} documents.",
    )


@handles("show_palette")
async def _show_palette(app, call: ActionCall) -> AppActionResult:
    if call.from_model:
        return manual_only_refusal(call)
    app.action_show_palette()
    return AppActionResult("completed", "Opened command palette.")


@handles("focus_project")
async def _focus_project(app, call: ActionCall) -> AppActionResult:
    app.action_focus_project()
    return AppActionResult("completed", "Focused Project.")


@handles("focus_document")
async def _focus_document(app, call: ActionCall) -> AppActionResult:
    app.action_focus_document()
    return AppActionResult("completed", "Focused Document.")


@handles("focus_basket")
async def _focus_basket(app, call: ActionCall) -> AppActionResult:
    app.action_focus_basket()
    return AppActionResult("completed", "Focused Basket.")


@handles("focus_notebook")
async def _focus_notebook(app, call: ActionCall) -> AppActionResult:
    app.action_focus_workflow()
    return AppActionResult("completed", "Focused Notebook.")


@handles("focus_inspector")
async def _focus_inspector(app, call: ActionCall) -> AppActionResult:
    app.action_focus_inspector()
    return AppActionResult("completed", "Focused Inspector.")
