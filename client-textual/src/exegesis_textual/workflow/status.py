"""Compact notebook toolbar copy; original messages remain available in full."""
from __future__ import annotations

import re

from exegesis_textual.actions.registry import app_action_specs, validate_action_copy


CONTEXT_OVERAGE_TITLE = "Request Not Sent: Context Too Large"


def context_overage_message(count_line: str) -> str:
    """Keep fixed-context and output-reserve refusals consistent."""
    return (
        f"{CONTEXT_OVERAGE_TITLE}\n\n{count_line}\n\n"
        "Compaction only reduces notebook chat history.\n\n"
        "Please remove basket items, use excerpts instead of whole files, or switch to a smaller current document."
    )


# Sentence fragments are separate from short control labels and model tool guidance.
_ACTION_REQUESTS = {
    "search_documents": "search the project documents",
    "open_document": "open a document",
    "open_search_result": "open a search result",
    "show_context_status": "view context usage",
    "focus_project": "focus the project browser",
    "focus_document": "focus the document editor",
    "focus_basket": "focus the context basket",
    "focus_notebook": "focus the notebook",
    "focus_inspector": "focus the inspector",
    "draft_into_document": "draft text in the current document",
    "rewrite_selection": "rewrite the selected text",
    "accept_proposal": "apply the proposal",
    "reject_proposal": "reject the proposal",
    "add_excerpt_to_basket": "add an excerpt to the basket",
    "add_document_to_basket": "add a document to the basket",
    "remove_basket_item": "remove the selected basket item",
    "save_summary": "generate a summary",
    "save_transcript": "save the chat transcript",
    "review_generated_a2ui_promotion": "review the suggested view",
    "compact_chat": "compact the chat",
    "start_new_chat_from_compaction": "start a new chat",
    "close_chat": "close the chat",
    "move_document_to_trash": "move the document to trash",
    "restore_trash_item": "restore the item from trash",
    "show_palette": "open the command palette",
    "close_document_tab": "close the document tab",
    "save_current_document": "save the current document",
    "rename_project": "rename the project",
    "new_project": "create a new project",
    "delete_project": "remove the project",
    "open_project_browser": "open the project browser",
    "change_projects_directory": "change where projects are stored",
    "model_settings": "configure models and providers",
    "settings": "open settings",
    "local_search_settings": "configure local search",
    "privacy_settings": "review privacy and sharing choices",
    "project_security": "manage project access",
    "lock_project": "lock the project",
    "document_history": "read document history",
    "support_bundle": "export a redacted support bundle",
    "create_draft": "create a new draft",
    "create_memo": "create a new memo",
    "create_summary": "create a new summary",
    "create_transcript": "create a new transcript",
    "create_literature": "create a new literature document",
    "create_folder": "create a new folder",
    "update_selected_project_item": "update the selected item",
    "import_document": "import a document",
    "import_folder": "import documents from a folder",
    "permanently_delete_trash_item": "delete the item permanently",
    "save_short_summary": "generate a short summary",
    "save_medium_summary": "generate a medium summary",
    "save_long_summary": "generate a long summary",
    "new_chat": "start a new chat",
    "restart_exegesis": "restart Exegesis",
    "reset_stock_fixture": "reset the stock test project",
    "quit": "quit Exegesis",
}
_SHORT_REQUESTS = {
    "draft_into_document": "draft text", "rewrite_selection": "rewrite text",
    "start_new_chat_from_compaction": "start a new chat",
    "add_excerpt_to_basket": "add an excerpt", "add_document_to_basket": "add a document",
    "save_transcript": "save the transcript", "move_document_to_trash": "move to trash",
    "restore_trash_item": "restore from trash", "close_document_tab": "close the tab",
    "save_current_document": "save the document", "create_transcript": "create a transcript",
    "create_literature": "create literature", "update_selected_project_item": "update the item",
    "permanently_delete_trash_item": "delete permanently",
    "save_short_summary": "generate a summary", "save_medium_summary": "generate a summary", "save_long_summary": "generate a summary",
}
_ACTIVITY_VERBS = dict(zip(
    "search open view focus draft rewrite apply reject add generate save compact start close move restore rename create remove change configure review manage lock read export update import delete restart reset quit perform".split(),
    "searching opening viewing focusing drafting rewriting applying rejecting adding generating saving compacting starting closing moving restoring renaming creating removing changing configuring reviewing managing locking reading exporting updating importing deleting restarting resetting quitting performing".split(), strict=True))
_ACTION_LABELS = {spec.id: spec.label for spec in app_action_specs(include_local_developer=True)}
_LEGACY_CANCELLATIONS = {
    "Project rename cancelled.": "rename_project",
    "Update cancelled.": "update_selected_project_item",
    "Restore cancelled.": "restore_trash_item",
    "Summary generation cancelled.": "save_summary",
}


def _validate_request_copy() -> None:
    validate_action_copy(_ACTION_REQUESTS, _ACTION_LABELS, name="Action request")
    validate_action_copy(_SHORT_REQUESTS, _ACTION_LABELS, name="Short action request", complete=False)
    validate_action_copy(dict.fromkeys(_LEGACY_CANCELLATIONS.values(), "cancellation"), _ACTION_LABELS,
                         name="Legacy cancellation", complete=False)
    phrases = (*_ACTION_REQUESTS.values(), *_SHORT_REQUESTS.values())
    unknown_verbs = sorted({phrase.split(" ", 1)[0] for phrase in phrases if " " not in phrase or phrase.split(" ", 1)[0] not in _ACTIVITY_VERBS})
    if unknown_verbs:
        raise ValueError(f"Action request phrases need a leading verb with an activity form: {unknown_verbs}")


_validate_request_copy()


def action_description(action_id: str, *, activity: bool = False, short: bool = False) -> str:
    phrase = _ACTION_REQUESTS.get(action_id, "perform the requested operation")
    if short:
        phrase = _SHORT_REQUESTS.get(action_id, phrase)
    verb, rest = phrase.split(" ", 1)
    return f"{_ACTIVITY_VERBS[verb]} {rest}" if activity else phrase


def action_confirmation_message(action_id: str) -> str:
    if action_id == "compact_chat":
        return "Exegesis will compact this chat and save its full transcript to Compacted Conversations."
    if action_id == "start_new_chat_from_compaction":
        return "Exegesis will open a blank Notebook chat and keep the current conversation available."
    return f"Please confirm that you want to {action_description(action_id)}."


def action_confirmation_label(action_id: str) -> str:
    phrase = action_description(action_id)
    return phrase[:1].upper() + phrase[1:]


def manual_action_message(action_id: str) -> str:
    return f"Please use the app controls to {action_description(action_id)}."


def inactive_action_message(action_id: str) -> str:
    return f"The request to {action_description(action_id)} is no longer active."


def action_progress_message(action_id: str) -> str:
    activity = action_description(action_id, activity=True)
    return activity[:1].upper() + activity[1:] + "..."


def cancelled_action_message(action_id: str) -> str:
    return f"Cancelled {action_description(action_id, activity=True)}."


def action_result_message(action_id: str, message: str, *, label: str | None = None) -> str:
    """Modernize exact legacy cancellation copy without mutating saved entries."""
    old_label = label if label is not None else _ACTION_LABELS.get(action_id)
    if message == f"Cancelled {old_label}." or _LEGACY_CANCELLATIONS.get(message) == action_id:
        return cancelled_action_message(action_id)
    if message == f"{old_label} must be invoked manually from Exegesis.":
        return manual_action_message(action_id)
    if message == f"{old_label} is no longer active.":
        return inactive_action_message(action_id)
    if message == f"Confirming {old_label}.":
        return action_progress_message(action_id)
    failure = f"{old_label} failed: "
    if message.startswith(failure):
        return f"Could not {action_description(action_id)}: " + message[len(failure):]
    if message == "Document creation cancelled." and action_id.startswith("create_"):
        return cancelled_action_message(action_id)
    return message


def notebook_message_text(message: str) -> str:
    for action_id, label in _ACTION_LABELS.items():
        display = action_result_message(action_id, message, label=label)
        if display != message:
            return display
        if message == f"{label} requires confirmation before Exegesis changes project state.":
            return action_confirmation_message(action_id)
    return "Cancelled creating a document." if message == "Document creation cancelled." else message


_LABELS = {
    "The model copied document context into the draft. Request a new draft to try again.": "Draft blocked: copied context",
    "Saved versions cannot be changed. You can only read history for the open document.": "History is read-only",
    "Main Chat cannot be renamed.": "Main Chat is protected",
    "Chat name could not be saved. The previous name was kept.": "Chat rename failed",
    "Wait for the current response to finish before compacting.": "Response in progress",
    "Wait for the current response to finish.": "Response in progress",
    "Not enough notebook history to compact yet.": "Not enough history to compact",
    "Notebook context compacted. Raw history is still saved.": "Chat compacted",
    "Apply or reject the current revision proposal first.": "Review the current proposal",
    "Select text in the document before requesting a rewrite.": "Select text to rewrite",
    "Enter a search query first.": "Enter a search query",
    "Local search could not complete. Your documents were not changed.": "Search failed",
    "Searching locally...": "Searching...",
    "Open Model Settings and save an API key before using model actions.": "Set up a model in Settings",
    "Search works locally. Open Model Settings to enable Draft, Rewrite, and Chat.": "Keyword search available",
    "Full transcript withheld from non-confidential model context.": "Transcript context withheld",
    "Stopped response.": "Response stopped",
    "Started a new chat instead of compacting.": "New chat started",
    "Model reported context limit. Compact to continue or start a new chat.": "Context full: compact chat",
    "Choose Compact to Continue or Start New Chat.": "Compact or start a new chat",
    "No available search results to add.": "No results to add",
    "A search source is no longer available. Search again before adding it.": "Source unavailable: search again",
    "A search result is from an older document version. Search again before adding it.": "Source changed: search again",
    "This search result is from an older document version. Run the search again before opening it.": "Source changed: search again",
    "This search source is no longer available. Run the search again before opening it.": "Source unavailable: search again",
    "This search source could not be verified. Nothing was opened. Search again.": "Source verification failed",
    "Project changed. Search again before opening results.": "Project changed: search again",
    "A search passage has no current verified range. Search again before adding it.": "Passage changed: search again",
    "Search sources could not be verified. Nothing was added. Search again.": "Source verification failed",
    "Project changed. Search again before adding results.": "Project changed: search again",
    "Basket changes could not be saved. The previous basket was restored; nothing from this batch was added.": "Basket save failed; unchanged",
    "Draft generation finished, but the proposal could not be prepared.": "Draft proposal unavailable",
    "The shell action dispatcher is unavailable.": "Action unavailable",
}

_PREFIX_LABELS = (
    ("Chat name could not", "Chat rename failed"),
    ("Renamed chat:", "Chat renamed"),
    ("Rewrite could not start:", "Rewrite could not start"),
    ("Draft could not start:", "Draft could not start"),
    ("Rewrite discarded:", "Rewrite discarded"),
    ("Draft proposal could not be registered", "Draft proposal unavailable"),
    ("Draft decision could not be completed", "Draft decision failed: retry"),
    ("Rewrite decision could not be completed", "Rewrite decision failed: retry"),
    ("Draft inserted into ", "Draft inserted"),
    ("Revision proposal ready for ", "Proposal ready"),
    ("Generating draft proposal", "Preparing draft..."),
    ("Generating rewrite proposal", "Preparing rewrite..."),
    ("Applied draft to ", "Draft applied"),
    ("Applied rewrite to ", "Rewrite applied"),
    ("Rejected draft for ", "Draft rejected"),
    ("Rejected rewrite for ", "Rewrite rejected"),
    ("Accepted notebook proposal", "Proposal accepted"),
    ("Rejected notebook proposal", "Proposal rejected"),
    ("No active notebook card to ", "No active card"),
    ("Unknown app action", "Action unavailable"),
    ("Operation denied:", "Operation denied"),
    ("Full transcripts cannot be added", "Transcript admission denied"),
    ("Transcripts and transcript excerpts require a confidential local model", "Transcript admission denied"),
    ("Transcript excerpts require a confidential local model", "Transcript admission denied"),
    ("Document not found:", "Document not found"),
    ("Request not sent: current document and basket context", "Context too large: reduce basket"),
    ("Request Not Sent ", "Context too large: reduce basket"),
    ("Request Not Sent: Context Too Large ", "Context too large: reduce basket"),
    ("Saved transcript:", "Transcript saved"),
    ("Compacted chat and saved full transcript:", "Chat compacted"),
    ("Created folder ", "Folder created"),
    ("Using existing folder ", "Folder already exists"),
    ("Created ", "Item created"),
    ("Updated ", "Item updated"),
    ("Added document ", "Document added to basket"),
    ("Added excerpt from ", "Excerpt added to basket"),
    ("No changes needed for ", "No changes needed"),
    ("No unsaved changes in ", "No unsaved changes"),
    ("Saved ", "Saved"),
)


MANUAL_ACTION_LABEL = "Manual action required"
INACTIVE_ACTION_LABEL = "Request no longer active"


def cancelled_action_label(action_id: str) -> str:
    return "Cancelled " + action_description(action_id, activity=True, short=True)


def action_progress_label(action_id: str) -> str:
    activity = action_description(action_id, activity=True, short=True)
    return activity[:1].upper() + activity[1:] + "..."


def search_count_label(count: int) -> str:
    return f"Search: {count} {'document' if count == 1 else 'documents'}"


def basket_processed_label(count: int, kind: str) -> str:
    return f"Basket: {count} {kind}{'' if count == 1 else 's'} processed"


def notebook_status_label(message: str) -> str:
    """Summarize known statuses without changing card, audit or transcript text.

    Emitters that know their outcome pass a compact label with the status
    instead; this matching covers unlabelled and previously saved messages.
    """
    text = " ".join(message.split())
    # Provider errors and future actions keep their first sentence, not a guessed
    # success label. The widget ellipsizes to its actual available cell width.
    return matched_status_label(text) or notebook_message_text(text).partition(". ")[0].rstrip(".")


def matched_status_label(message: str) -> str:
    """Return the compact label the wording tables give ``message``, or "" if none match.

    This is the fallback for statuses that arrive without an emitter label:
    previously saved messages, engine text and other unlabelled callers.
    """
    text = " ".join(message.split())
    text = notebook_message_text(text)
    for action_id, label in _ACTION_LABELS.items():
        if text == cancelled_action_message(action_id):
            return cancelled_action_label(action_id)
        if text == action_confirmation_message(action_id):
            return label
        if text == manual_action_message(action_id):
            return MANUAL_ACTION_LABEL
        if text == inactive_action_message(action_id):
            return INACTIVE_ACTION_LABEL
        if text == action_progress_message(action_id):
            return action_progress_label(action_id)
        if text.startswith(f"Could not {action_description(action_id)}:"):
            return "Could not " + action_description(action_id, short=True)
    if text == "Document creation cancelled.":
        return "Cancelled creating a document"
    if text in _LABELS:
        return _LABELS[text]
    confirmation = re.fullmatch(r"(.+) requires confirmation before Exegesis changes project state\.", text)
    if confirmation:
        return confirmation[1]
    matches = re.fullmatch(r"Search (?:found|returned) (\d+) (?:matching )?document(?:\(s\)|s)?(?:: .+)?\.", text)
    if matches:
        return search_count_label(int(matches[1]))
    basket = re.fullmatch(r"Processed (\d+) (excerpt|document)\(s\) for the basket; existing items are not duplicated\.", text)
    if basket:
        return basket_processed_label(int(basket[1]), basket[2])
    if text.startswith("Enter a ") and text.endswith(" first."):
        return text.removesuffix(" first.")
    if text.endswith(" is no longer active."):
        return "Card no longer active"
    if text.endswith(" must be invoked manually from Exegesis."):
        return MANUAL_ACTION_LABEL
    if re.fullmatch(r"Moved .+ to trash\.", text):
        return "Moved to trash"
    if re.fullmatch(r"Could not move .+ to trash\.", text):
        return "Move to trash failed"
    for prefix, label in _PREFIX_LABELS:
        if text.startswith(prefix):
            return label
    return ""
