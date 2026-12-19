"""The words the command line accepts for each command's action, in help order.

The CLI parser and typed command handlers share these tuples. Help and error
messages list the action names in this order.
"""

from __future__ import annotations

# db: the two setup verbs, then the document lifecycle verbs.
DB_SETUP_ACTIONS: tuple[str, ...] = ("create", "init")
DB_LIFECYCLE_ACTIONS: tuple[str, ...] = (
    "edit",
    "version",
    "trash",
    "logical-delete",
    "permanent-delete",
    "restore",
    "reopen",
)
DB_ACTIONS: tuple[str, ...] = DB_SETUP_ACTIONS + DB_LIFECYCLE_ACTIONS
# A word the command line takes for another; the handler's input only ever
# sees the action it stands for.
DB_ACTION_ALIASES: dict[str, str] = {"logical-delete": "permanent-delete"}
# The CLI parser and typed DB input validate against this table. Each action
# lists its options in usage order. An omitted action takes no options.
DB_ACTION_OPTIONS: dict[str, tuple[str, ...]] = {
    "edit": ("--label",),
    "version": ("--limit", "--with-content"),
    "logical-delete": ("--confirm",),
    "permanent-delete": ("--confirm",),
}
# The words that take --confirm.
DB_CONFIRMABLE_ACTIONS: tuple[str, ...] = tuple(
    action for action, options in DB_ACTION_OPTIONS.items() if "--confirm" in options
)
# The actions whose positionals end with the document's new content.
DB_CONTENT_ACTIONS: tuple[str, ...] = ("edit",)


def db_action_takes(action: str | None, option: str) -> bool:
    """Whether the db action (None for the bare status form) takes the option."""
    return option in DB_ACTION_OPTIONS.get(action or "", ())

A2UI_ACTIONS: tuple[str, ...] = (
    "list",
    "validate",
    "show",
    "local-inspect",
    "review",
    "export",
)
A2UI_REVIEW_DECISIONS: tuple[str, ...] = ("under_review", "rejected")
REGISTRY_ACTIONS: tuple[str, ...] = ("list", "validate", "tools")
REGISTRY_PROVIDERS: tuple[str, ...] = (
    "normalized",
    "openai",
    "claude",
    "google",
    "mistral",
)


def spoken_list(words: tuple[str, ...], conjunction: str = "or", *, serial_comma: bool = True) -> str:
    """Join words as a sentence lists them: ``a, b, or c`` (``a, b or c`` without the serial comma)."""
    if len(words) < 2:
        return "".join(words)
    head = ", ".join(words[:-1])
    separator = f", {conjunction} " if serial_comma and len(words) > 2 else f" {conjunction} "
    return f"{head}{separator}{words[-1]}"
