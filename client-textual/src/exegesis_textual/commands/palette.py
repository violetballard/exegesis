from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

from rich.markup import escape
from textual.app import ComposeResult
from textual.binding import Binding
from textual.command import Command, CommandInput, CommandList, CommandPalette, DiscoveryHit, Hit, Hits, Provider
from textual.content import Content
from textual.style import Style

from exegesis_textual.actions.registry import AppActionSpec, palette_action_specs, validate_action_copy
from exegesis_textual.services.projects import is_local_developer_mode
from exegesis_textual.widgets.clipboard_input import INPUT_WORD_NAVIGATION_BINDINGS, paste_single_line_from_clipboard


@dataclass(frozen=True)
class PaletteCommand:
    key: str
    label: str
    description: str
    action: str
    action_id: str = ""
    category: str = "Application"


def _command_display(command: PaletteCommand, *, categorized: bool = False) -> str:
    prefix = f"{command.category} > " if categorized else ""
    shortcut = f" [{command.key}]" if command.key and command.key != "palette" else ""
    return f"{prefix}{command.label}{shortcut}"


_CATEGORY_ORDER = ("Project", "Document", "Basket", "Notebook", "Inspector", "Navigation", "Settings", "Application", "Developer")

# Palette help is UI copy, not the routing instructions sent to models.
_PALETTE_DESCRIPTIONS = {
    "search_documents": "Find matching passages in your project.",
    "focus_project": "Move focus to the project browser.",
    "focus_document": "Move focus to the current document.",
    "focus_basket": "Move focus to the context basket.",
    "focus_notebook": "Move focus to the notebook.",
    "focus_inspector": "Move focus to the Inspector.",
    "draft_into_document": "Propose new text for the current document or a section.",
    "rewrite_selection": "Propose a revision of selected text or a document section.",
    "accept_proposal": "Accept the current proposal or confirm a pending action.",
    "reject_proposal": "Reject the current proposal or cancel a pending action.",
    "add_excerpt_to_basket": "Add selected text to the context basket.",
    "add_document_to_basket": "Add the whole document to the context basket.",
    "save_transcript": "Save this conversation as a transcript in the project.",
    "compact_chat": "Shorten this chat's context and save its full transcript.",
    "close_chat": "Close the current chat; Main Chat stays open.",
    "move_document_to_trash": "Move the selected document to trash.",
    "restore_trash_item": "Restore the selected item from trash.",
    "show_palette": "Browse or search available commands.",
    "close_document_tab": "Close the current document tab.",
    "save_current_document": "Save changes to the current document.",
    "rename_project": "Change this project's name.",
    "new_project": "Create a new password-protected project.",
    "delete_project": "Remove this project from use while retaining its encrypted records.",
    "open_project_browser": "Browse, open, create, or remove projects.",
    "change_projects_directory": "Move all projects to a new folder safely.",
    "model_settings": "Choose a chat model, configure its connection, and test it.",
    "settings": "Open model, search, privacy, and project settings.",
    "local_search_settings": "Set up meaning-based search and check indexing progress.",
    "privacy_settings": "Review data handling and change optional sharing and research choices.",
    "project_security": "Manage this project's password, recovery key, and saved access.",
    "lock_project": "Save and lock this project until you unlock it again.",
    "document_history": "View saved versions and who or which model made each change.",
    "support_bundle": "Save a diagnostic bundle without research content or credentials.",
    "create_draft": "Create a new draft document to write in.",
    "create_memo": "Create a new memo document.",
    "create_summary": "Create a new summary document.",
    "create_transcript": "Create a new transcript document.",
    "create_literature": "Create a new literature document.",
    "create_folder": "Create a folder in the selected project section.",
    "update_selected_project_item": "Rename a chat, or rename or move a selected project item.",
    "import_document": "Copy Markdown documents into this project.",
    "permanently_delete_trash_item": "Remove a trashed item from use while retaining its encrypted records.",
    "save_short_summary": "Generate and save a summary of roughly 100 words.",
    "save_medium_summary": "Generate and save a summary of roughly 500 words.",
    "save_long_summary": "Generate and save a summary of roughly 1,000 words.",
    "new_chat": "Start a new notebook chat.",
    "restart_exegesis": "Save your work and restart Exegesis.",
    "reset_stock_fixture": "Preserve the current test state, restore the stock project, and restart.",
    "quit": "Save your work and quit Exegesis.",
}
validate_action_copy(
    _PALETTE_DESCRIPTIONS,
    (spec.id for spec in palette_action_specs(include_local_developer=True)),
    name="Palette description",
)


@dataclass
class CategorizedDiscoveryHit(DiscoveryHit):
    category: str = "Application"


class ExegesisCommandInput(CommandInput):
    BINDINGS = [Binding("ctrl+a", "select_all", "Select all", show=False), *INPUT_WORD_NAVIGATION_BINDINGS]

    def action_paste(self) -> None:
        paste_single_line_from_clipboard(self)


class ExegesisCommandPalette(CommandPalette):
    def compose(self) -> ComposeResult:
        # Preserve Textual's palette layout while applying our text-selection keys.
        for widget in super().compose():
            yield ExegesisCommandInput(placeholder=widget.placeholder, select_on_focus=widget.select_on_focus) if isinstance(widget, CommandInput) else widget

    def _refresh_command_list(self, command_list: CommandList, commands: list[Command], clear_current: bool) -> None:
        # Textual has no group-header API; isolate its list-refresh adapter here.
        if self.query_one(CommandInput).value.strip() or any(not isinstance(command.hit, DiscoveryHit) for command in commands):
            super()._refresh_command_list(command_list, commands, clear_current)
            return
        groups: dict[str, list[Command]] = {}
        for command in commands:
            groups.setdefault(getattr(command.hit, "category", "Application"), []).append(command)
        options: list[Command] = []
        for category in (*_CATEGORY_ORDER, *sorted(set(groups) - set(_CATEGORY_ORDER))):
            if category not in groups:
                continue
            heading = DiscoveryHit(category, lambda: None, text=category)
            options.append(Command(Content.from_markup(f"[bold #00ff00]{escape(category)}[/]"), heading,
                                   id=f"palette-category-{len(options)}", disabled=True))
            options.extend(groups[category])
        command_list.clear_options().add_options(options)
        command_list.highlighted = next((index for index, option in enumerate(options) if not option.disabled), None)
        self._list_visible = bool(commands)
        self._hit_count = len(commands)


def _palette_command_from_spec(spec: AppActionSpec) -> PaletteCommand:
    category = "Settings" if spec.result_kind == "settings" else spec.category.capitalize()
    if spec.category == "system" and category != "Settings":
        category = "Developer" if spec.id in {"restart_exegesis", "reset_stock_fixture"} else "Application"
    return PaletteCommand(
        spec.shortcut or "palette",
        spec.label,
        _PALETTE_DESCRIPTIONS.get(spec.id, "Run the selected command."),
        spec.action_name,
        spec.id,
        category,
    )


def default_palette_commands() -> tuple[PaletteCommand, ...]:
    return tuple(
        _palette_command_from_spec(spec)
        for spec in palette_action_specs(include_local_developer=is_local_developer_mode())
    )


def _bounded_match(query: str, candidate: str) -> tuple[float, tuple[int, ...]]:
    """Match greedily in linear space, never enumerate subsequence combinations."""
    needle = query.strip().casefold()
    if not needle:
        return 0.0, ()
    # Casefold can expand a character; highlights must use original offsets.
    parts = [char.casefold() for char in candidate]
    folded = "".join(parts)
    positions = [index for index, part in enumerate(parts) for _ in part]
    start = folded.find(needle)
    offsets: Iterable[int]
    if start >= 0:
        offsets = range(start, start + len(needle))
        score = 100.0 if folded == needle else 90.0 if start == 0 else 80.0
    else:
        matched: list[int] = []
        cursor = 0
        for char in needle:
            offset = folded.find(char, cursor)
            if offset < 0:
                return 0.0, ()
            matched.append(offset)
            cursor = offset + 1
        offsets = matched
        score = 20.0 + len(needle) / (matched[-1] - matched[0] + 1)
    return score, tuple(dict.fromkeys(positions[offset] for offset in offsets))


class ExegesisCommandProvider(Provider):
    """Expose Exegesis shell actions in Textual's native command palette."""

    def _callback_for(self, command: PaletteCommand) -> Callable[[], None]:
        def callback() -> None:
            dispatcher = getattr(self.app, "dispatch_app_action", None)
            if command.action_id and callable(dispatcher):
                if command.action_id == "save_current_document":
                    dispatch = dispatcher(command.action_id, source="palette", confirmed=True)
                else:
                    dispatch = dispatcher(command.action_id, source="palette")
                self.app.run_worker(dispatch, thread=False, exclusive=False)
                return
            self.app.run_worker(self.app.run_action(command.action), thread=False, exclusive=False)

        return callback

    async def search(self, query: str) -> Hits:
        for command in default_palette_commands():
            candidate = f"{command.label} {command.key} {command.description} {command.action_id} {command.category}"
            score, _ = _bounded_match(query, candidate)
            label_score, offsets = _bounded_match(query, command.label)
            if label_score:
                score = max(score, label_score + 100.0)
            if score > 0:
                display = Content(_command_display(command, categorized=True))
                prefix_length = len(command.category) + 3
                for offset in offsets:
                    if not command.label[offset].isspace():
                        display = display.stylize(self.match_style or Style(reverse=True), prefix_length + offset, prefix_length + offset + 1)
                yield Hit(
                    score,
                    display,
                    self._callback_for(command),
                    text=command.label,
                    help=command.description,
                )

    async def discover(self) -> Hits:
        for command in default_palette_commands():
            yield CategorizedDiscoveryHit(
                _command_display(command),
                self._callback_for(command),
                text=command.label,
                category=command.category,
            )


__all__ = ["ExegesisCommandPalette", "ExegesisCommandProvider", "PaletteCommand", "default_palette_commands"]
