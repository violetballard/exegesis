from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Callable, NoReturn

from exegesis_engine.api.commands.command_lookup import command_aliases, normalize_command_argv
from exegesis_engine.api.commands.command_vocabulary import (
    A2UI_REVIEW_DECISIONS,
    DB_ACTIONS,
    DB_CONTENT_ACTIONS,
    DB_SETUP_ACTIONS,
    REGISTRY_PROVIDERS,
    db_action_takes,
    spoken_list,
)
from exegesis_engine.config import validate_project_name
from exegesis_shared.models.a2ui_candidate import normalize_promotion_reviewer_label


class _ParsedProjectOption(str):
    source_token: str

    def __new__(cls, option: str, source_token: str) -> _ParsedProjectOption:
        instance = super().__new__(cls, option)
        instance.source_token = source_token
        return instance


class _CLIArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        super().error(f"parse_error: {message}")

    def _parse_optional(self, arg_string: str) -> Any:
        matches = super()._parse_optional(arg_string)
        if matches is None:
            return None
        # argparse versions return either one match tuple or a list of them.
        if isinstance(matches, list):
            return [self._preserve_project_token(match, arg_string) for match in matches]
        return self._preserve_project_token(matches, arg_string)

    @staticmethod
    def _preserve_project_token(match: tuple, arg_string: str) -> tuple:
        action, option, *rest = match
        # Abbreviations use the canonical name in diagnostics.
        if isinstance(action, _UniqueProjectOptionAction) and arg_string.startswith(f"{option}="):
            return action, _ParsedProjectOption(option, arg_string), *rest
        return match


@dataclass
class _ProjectOptionParseState:
    first_option_token: str | None = None
    closeout_name_follows_option: bool = False


class _UniqueProjectOptionAction(argparse.Action):
    def __init__(
        self,
        *args: Any,
        project_state: _ProjectOptionParseState,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._project_state = project_state

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        token = (
            option_string.source_token if isinstance(option_string, _ParsedProjectOption) else option_string or "--project"
        )
        if self._project_state.first_option_token is not None or getattr(namespace, self.dest, None) is not None:
            parser.error(f"unexpected argument: {token}")
        self._project_state.first_option_token = token
        if isinstance(values, Path):
            setattr(namespace, self.dest, values)
        elif values is not None:
            val_str = values if isinstance(values, str) else str(values)
            try:
                validated = validate_project_name(val_str)
            except (ValueError, TypeError) as exc:
                parser.error(f"argument {option_string or '--project'}: {exc}")
            setattr(namespace, self.dest, validated)
        else:
            setattr(namespace, self.dest, None)


class _CloseoutProjectNameAction(argparse.Action):
    def __init__(
        self, *args: Any, project_state: _ProjectOptionParseState, **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._project_state = project_state

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | None,
        option_string: str | None = None,
    ) -> None:
        self._project_state.closeout_name_follows_option = self._project_state.first_option_token is not None
        setattr(namespace, self.dest, values)


def _add_project_option(
    parser: argparse.ArgumentParser | argparse._MutuallyExclusiveGroup,
    *,
    project_state: _ProjectOptionParseState,
    preserve_existing: bool = False,
) -> None:
    """Add a project selector without shadowing a parent parser's value."""
    parser.add_argument(
        "--project",
        action=_UniqueProjectOptionAction,
        project_state=project_state,
        default=argparse.SUPPRESS if preserve_existing else None,
        help="Project name to inspect under local app data directory.",
    )


def _add_application_project_options(
    parser: argparse.ArgumentParser,
    *,
    project_state: _ProjectOptionParseState,
    preserve_existing: bool = False,
) -> None:
    options = parser.add_mutually_exclusive_group()
    _add_project_option(options, project_state=project_state, preserve_existing=preserve_existing)
    options.add_argument(
        "--app-project", dest="application_project", type=_parse_application_project,
        action=_UniqueProjectOptionAction, project_state=project_state, metavar="DIRECTORY",
        default=argparse.SUPPRESS if preserve_existing else None,
        help="Absolute directory of an existing encrypted application project",
    )



TERMINAL_DEFAULT_INPUT_TOKENS = 120
TERMINAL_DEFAULT_CONSTRAINTS_COUNT = 0
TERMINAL_DEFAULT_SKU_GB = 128


@dataclass(frozen=True)
class CLIArgs:
    """The parsed command line, one field per option of every command.

    Each command fills only the fields its own parser declares; every other
    field keeps the default written here. Parser destinations carry these
    field names, so a new option is one ``add_argument`` and one field.
    """

    command: str
    project: str | None = None
    application_project: Path | None = None
    original: str | None = None
    proposed: str | None = None
    diff_preview_action: str = "preview"
    terminal_message: str | None = None
    terminal_operation_kind: str | None = None
    terminal_section_type: str | None = None
    terminal_user_intent: str | None = None
    terminal_input_tokens: int = TERMINAL_DEFAULT_INPUT_TOKENS
    terminal_constraints_count: int = TERMINAL_DEFAULT_CONSTRAINTS_COUNT
    terminal_requires_multi_step_tools: bool = False
    terminal_sku_gb: int = TERMINAL_DEFAULT_SKU_GB
    terminal_qwen_available: bool = False
    terminal_runtime_supports_qwen: bool = False
    event_id: str | None = None
    output_path: str | None = None
    support_bundle_sources: bool = False
    a2ui_action: str | None = None
    a2ui_file: str | None = None
    a2ui_id: str | None = None
    a2ui_review_status: str | None = None
    a2ui_actor: str | None = None
    a2ui_promotion_status: str | None = None
    registry_action: str | None = None
    registry_provider: str | None = None
    db_action: str | None = None
    db_document_id: str | None = None
    db_exact_document_id: str | None = None
    db_content: str | None = None
    db_label: str | None = None
    db_confirm: bool = False
    db_limit: int | None = None
    db_with_content: bool = False


_CLI_ARGS_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(CLIArgs) if f.name != "command")

# A command's parser may name one step to run after argparse, for the rules
# argparse cannot express. It receives the top-level parser (for usage
# errors), the namespace and the normalized argv.
_FinishStep = Callable[[argparse.ArgumentParser, argparse.Namespace, _ProjectOptionParseState], None]
_FINISH_DEST = "_cli_finish"


def _parse_provenance_event_id(value: str) -> str:
    if not value.strip() or "\x00" in value:
        raise argparse.ArgumentTypeError("event ID must be non-blank text")
    return value


def _parse_nonblank_text(value: str) -> str:
    if not value.strip() or "\x00" in value:
        raise argparse.ArgumentTypeError("must be non-blank text without null bytes")
    return value


def _parse_application_project(value: str) -> Path:
    path = Path(_parse_nonblank_text(value))
    if not path.is_absolute() or ".." in path.parts:
        raise argparse.ArgumentTypeError("use an absolute project directory without parent segments")
    return path


def _parse_a2ui_review_decision(value: str) -> str:
    decision = value.strip().lower()
    if decision not in A2UI_REVIEW_DECISIONS:
        raise argparse.ArgumentTypeError("review decision must be under_review or rejected")
    return decision


def _parse_promotion_reviewer_label(value: str) -> str:
    try:
        return normalize_promotion_reviewer_label(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(
            "reviewer label must contain 1 to 80 printable characters"
        ) from exc


def _normalize_argv(argv: list[str] | None) -> list[str]:
    raw = list(sys.argv[1:] if argv is None else argv)
    return list(normalize_command_argv(raw))


def _validate_db_action_args(
    parser: argparse.ArgumentParser,
    ns: argparse.Namespace,
    _project_state: _ProjectOptionParseState,
) -> None:
    """Reject DB arguments that the selected action would otherwise ignore."""
    action = getattr(ns, "db_action", None)
    document_id = getattr(ns, "db_document_id", None)
    exact_id = getattr(ns, "db_exact_document_id", None)
    content = getattr(ns, "db_content", None)
    if action in DB_SETUP_ACTIONS and ns.application_project is not None:
        parser.error("--app-project requires an existing application project")

    if action is None or action in DB_SETUP_ACTIONS:
        if document_id is not None or exact_id is not None:
            parser.error("unexpected document selector")
        if content is not None:
            parser.error("unexpected document content")
    else:
        if exact_id is not None and action in DB_CONTENT_ACTIONS and content is None:
            ns.db_content = content = document_id
            ns.db_document_id = document_id = None
        if exact_id is not None and document_id is not None:
            parser.error("choose a current document label or --document-id")
        selector = exact_id if exact_id is not None else document_id
        if selector is None or not selector.strip():
            parser.error(f"a document label or --document-id is required for db action '{action}'")
        if action in DB_CONTENT_ACTIONS:
            if content is None:
                parser.error(f"content is required for db action '{action}'")
        elif content is not None:
            parser.error("unexpected document content")

    if getattr(ns, "db_label", None) is not None and not db_action_takes(action, "--label"):
        parser.error("unexpected argument: --label")
    if bool(getattr(ns, "db_confirm", False)) and not db_action_takes(action, "--confirm"):
        parser.error("unexpected argument: --confirm")
    if getattr(ns, "db_limit", None) is not None:
        if not db_action_takes(action, "--limit"):
            parser.error("unexpected argument: --limit")
        if ns.db_limit < 0:
            parser.error("argument --limit: must be non-negative")
    if bool(getattr(ns, "db_with_content", False)) and not db_action_takes(action, "--with-content"):
        parser.error("unexpected argument: --with-content")


def _validate_support_bundle_args(
    parser: argparse.ArgumentParser,
    ns: argparse.Namespace,
    _project_state: _ProjectOptionParseState,
) -> None:
    if ns.support_bundle_sources and ns.output_path is not None:
        parser.error("--sources cannot be combined with an output path")


def _resolve_closeout_project(
    parser: argparse.ArgumentParser,
    ns: argparse.Namespace,
    project_state: _ProjectOptionParseState,
) -> None:
    """Take one closeout selector from the positional name or either option.

    When both are given, the error names whichever of the two came second.
    """
    closeout_pos = getattr(ns, "closeout_project", None)
    if closeout_pos is not None and getattr(ns, "application_project", None) is not None:
        parser.error("a positional project name cannot be combined with --app-project")
    project = getattr(ns, "project", None)
    if closeout_pos is not None and project is not None:
        token = closeout_pos if project_state.closeout_name_follows_option else project_state.first_option_token
        parser.error(f"unexpected argument: {token}")
    elif closeout_pos is not None:
        try:
            ns.project = validate_project_name(closeout_pos)
        except ValueError as exc:
            parser.error(str(exc))


_SubParsers = Any  # argparse._SubParsersAction is private


def _add_patch_review_parsers(sub: _SubParsers, project_state: _ProjectOptionParseState) -> None:
    p_diff = sub.add_parser(
        "diff-preview",
        aliases=command_aliases("diff-preview"),
        help="Preview unified diff output",
    )
    p_diff.add_argument(
        "diff_preview_action",
        nargs="?",
        choices=("preview", "apply", "reject"),
        default="preview",
        help="Patch review action to perform.",
    )
    p_diff.add_argument("--original", help="Original text")
    p_diff.add_argument("--proposed", help="Proposed text")

    p_patch_apply = sub.add_parser("patch-apply", help="Apply proposed patch text")
    p_patch_apply.add_argument("--original", help="Original text")
    p_patch_apply.add_argument("--proposed", help="Proposed text")
    p_patch_apply.set_defaults(diff_preview_action="apply")

    p_patch_reject = sub.add_parser("patch-reject", help="Reject proposed patch text")
    p_patch_reject.add_argument("--original", help="Original text")
    p_patch_reject.add_argument("--proposed", help="Proposed text")
    p_patch_reject.set_defaults(diff_preview_action="reject")


def _add_terminal_parser(sub: _SubParsers, project_state: _ProjectOptionParseState) -> None:
    p_terminal = sub.add_parser(
        "terminal",
        help="Show the terminal model-routing decision for the given flags (calls no model)",
    )
    p_terminal.add_argument(
        "--message", dest="terminal_message", metavar="MESSAGE", help="User terminal input"
    )
    p_terminal.add_argument(
        "--operation-kind",
        dest="terminal_operation_kind",
        choices=[
            "terminal_chat",
            "terminal_query",
            "terminal_tool_orchestration",
            "terminal_outline_request",
            "terminal_synthesis_request",
        ],
        default="terminal_chat",
    )
    p_terminal.add_argument(
        "--section-type",
        dest="terminal_section_type",
        metavar="SECTION_TYPE",
        help="Optional section type context",
    )
    p_terminal.add_argument(
        "--user-intent",
        dest="terminal_user_intent",
        metavar="USER_INTENT",
        help="Optional user intent label",
    )
    p_terminal.add_argument(
        "--input-tokens",
        dest="terminal_input_tokens",
        metavar="INPUT_TOKENS",
        type=int,
        default=TERMINAL_DEFAULT_INPUT_TOKENS,
    )
    p_terminal.add_argument(
        "--constraints-count",
        dest="terminal_constraints_count",
        metavar="CONSTRAINTS_COUNT",
        type=int,
        default=TERMINAL_DEFAULT_CONSTRAINTS_COUNT,
    )
    p_terminal.add_argument(
        "--requires-multi-step-tools",
        dest="terminal_requires_multi_step_tools",
        action="store_true",
    )
    p_terminal.add_argument(
        "--sku-gb",
        dest="terminal_sku_gb",
        metavar="SKU_GB",
        type=int,
        default=TERMINAL_DEFAULT_SKU_GB,
    )
    p_terminal.add_argument(
        "--qwen-available", dest="terminal_qwen_available", action="store_true"
    )
    p_terminal.add_argument(
        "--runtime-supports-qwen", dest="terminal_runtime_supports_qwen", action="store_true"
    )


def _add_db_parser(sub: _SubParsers, project_state: _ProjectOptionParseState) -> None:
    p_db = sub.add_parser(
        "db",
        aliases=command_aliases("db"),
        help="Verify SQLite project storage and indexing status",
    )
    _add_application_project_options(p_db, project_state=project_state)
    p_db.add_argument(
        "db_action",
        nargs="?",
        default=None,
        choices=DB_ACTIONS,
        help=(
            "Optional DB action. 'create'/'init' initialize storage; "
            "'edit', 'version', 'trash', 'permanent-delete' (alias 'logical-delete'), "
            "'restore'/'reopen' manage document lifecycle. Document mutations dispatch audited "
            "application actions in the project unlocked with EXEGESIS_PROJECT_PASSWORD "
            "or EXEGESIS_PROJECT_RECOVERY_KEY. Use --project to select a Developer project."
        ),
    )
    p_db.add_argument(
        "db_document_id",
        nargs="?",
        default=None,
        metavar="document_label",
        help="Current document label for lifecycle actions",
    )
    p_db.add_argument(
        "--document-id", dest="db_exact_document_id", help="Exact immutable document ID for lifecycle actions",
    )
    p_db.add_argument("db_content", nargs="?", default=None, help="Document content for the 'edit' action")
    p_db.add_argument(
        "--label",
        dest="db_label",
        default=None,
        help=(
            "Optional label for the 'edit' action. An edit keeps the document's "
            "category (the first segment of its label): it cannot move an existing "
            "document to another category, and a label in another category is refused"
        ),
    )
    p_db.add_argument(
        "--confirm",
        dest="db_confirm",
        action="store_true",
        help="Confirm the irreversible 'permanent-delete' action",
    )
    p_db.add_argument(
        "--limit",
        dest="db_limit",
        type=int,
        default=None,
        help="Limit the number of versions returned by 'version'",
    )
    p_db.add_argument(
        "--with-content",
        dest="db_with_content",
        action="store_true",
        help="Include full document content in 'version' output (bounded by default)",
    )
    p_db.set_defaults(**{_FINISH_DEST: _validate_db_action_args})


def _add_project_inspection_parsers(sub: _SubParsers, project_state: _ProjectOptionParseState) -> None:
    p_indexing = sub.add_parser(
        "indexing-status",
        aliases=command_aliases("indexing-status"),
        help="Verify SQLite project indexing status",
    )
    _add_application_project_options(p_indexing, project_state=project_state)
    p_provenance = sub.add_parser(
        "provenance",
        aliases=command_aliases("provenance"),
        help="Inspect trust-substrate event and execution provenance",
    )
    _add_application_project_options(p_provenance, project_state=project_state)
    p_provenance.add_argument(
        "event_id", nargs="?", default=None, type=_parse_provenance_event_id, help="Event ID to inspect"
    )

    p_support = sub.add_parser(
        "support-bundle",
        aliases=command_aliases("support-bundle"),
        help="Generate a redacted diagnostics support bundle",
    )
    _add_application_project_options(p_support, project_state=project_state)
    p_support.add_argument(
        "--sources",
        dest="support_bundle_sources",
        action="store_true",
        help="Print a redacted source lifecycle summary. Omit the output path with this option.",
    )
    p_support.add_argument(
        "output_path", nargs="?", default=None, type=_parse_nonblank_text,
        help="Output path for support bundle zip file",
    )
    p_support.set_defaults(**{_FINISH_DEST: _validate_support_bundle_args})


def _add_a2ui_parser(sub: _SubParsers, project_state: _ProjectOptionParseState) -> None:
    p_a2ui = sub.add_parser(
        "a2ui",
        aliases=command_aliases("a2ui"),
        help="Validate A2UI payloads and promotion candidates",
    )
    _add_application_project_options(p_a2ui, project_state=project_state)
    p_a2ui_sub = p_a2ui.add_subparsers(dest="a2ui_action", required=True)

    p_a2ui_list = p_a2ui_sub.add_parser("list", help="List local A2UI promotion candidates")
    _add_application_project_options(p_a2ui_list, project_state=project_state, preserve_existing=True)
    p_a2ui_list.add_argument(
        "a2ui_promotion_status",
        metavar="promotion_status",
        nargs="?",
        default=None,
        type=_parse_nonblank_text,
        help="Optional promotion status filter (e.g. promoted, rejected, under_review)",
    )

    p_a2ui_validate = p_a2ui_sub.add_parser(
        "validate",
        help="Validate A2UI candidate payload file",
        description=(
            "Validate an A2UI candidate payload file and add its candidates as drafts "
            "through an application action in the opened project. After the project "
            "is authenticated, the request and outcome are recorded in encrypted project audit."
        ),
    )
    _add_application_project_options(p_a2ui_validate, project_state=project_state, preserve_existing=True)
    p_a2ui_validate.add_argument(
        "a2ui_file", metavar="file", type=_parse_nonblank_text,
        help="Path to json file containing A2UI payload",
    )

    p_a2ui_show = p_a2ui_sub.add_parser(
        "show",
        help="Render the review-safe generic preview for a local A2UI candidate",
    )
    _add_application_project_options(p_a2ui_show, project_state=project_state, preserve_existing=True)
    p_a2ui_show.add_argument("a2ui_id", metavar="id", type=_parse_nonblank_text, help="Opaque review handle")

    p_a2ui_local_inspect = p_a2ui_sub.add_parser(
        "local-inspect",
        help="Inspect the full local A2UI candidate record (never review/export output)",
    )
    _add_application_project_options(p_a2ui_local_inspect, project_state=project_state, preserve_existing=True)
    p_a2ui_local_inspect.add_argument(
        "a2ui_id", metavar="id", type=_parse_nonblank_text, help="Opaque local review handle",
    )

    p_a2ui_review = p_a2ui_sub.add_parser(
        "review",
        help="Record a signed promotion review in the opened project",
        description=(
            "Record an explicit decision on a completed generated surface whose validation "
            "status is valid. The project "
            "device signs the decision through the application action executor, which "
            "records the request and outcome in encrypted project audit."
        ),
    )
    _add_application_project_options(p_a2ui_review, project_state=project_state, preserve_existing=True)
    p_a2ui_review.add_argument(
        "a2ui_id",
        metavar="id",
        type=_parse_nonblank_text,
        help="Opaque review handle returned by list",
    )
    p_a2ui_review.add_argument(
        "a2ui_review_status",
        metavar="status",
        type=_parse_a2ui_review_decision,
        choices=A2UI_REVIEW_DECISIONS,
        help="Move an eligible draft to under_review or rejected",
    )
    p_a2ui_review.add_argument(
        "a2ui_actor",
        metavar="actor",
        nargs="?",
        default=None,
        type=_parse_promotion_reviewer_label,
        help="Optional reviewer label (up to 80 characters) kept in encrypted local history",
    )

    p_a2ui_export = p_a2ui_sub.add_parser(
        "export",
        help="Export the default redacted, review-safe A2UI candidate bundle",
    )
    _add_application_project_options(p_a2ui_export, project_state=project_state, preserve_existing=True)
    p_a2ui_export.add_argument(
        "a2ui_id",
        metavar="id",
        type=_parse_nonblank_text,
        help="Opaque review handle returned by validate or list",
    )
    p_a2ui_export.add_argument(
        "output_path",
        nargs="?",
        default=None,
        type=_parse_nonblank_text,
        help="Optional output path; defaults to a2ui-review-redacted.json without overwriting it",
    )


def _add_registry_parser(sub: _SubParsers, project_state: _ProjectOptionParseState) -> None:
    p_registry = sub.add_parser(
        "registry",
        aliases=command_aliases("registry"),
        help="Inspect AppAction registry and provider tool declarations",
    )
    p_registry_sub = p_registry.add_subparsers(dest="registry_action", required=True)
    p_registry_sub.add_parser("list", help="List all registered AppActions")
    p_registry_sub.add_parser("validate", help="Validate the client action registry specs")

    p_registry_tools = p_registry_sub.add_parser("tools", help="List provider tool declarations")
    p_registry_tools.add_argument("registry_provider", type=lambda s: s.strip().lower(), choices=REGISTRY_PROVIDERS, help="Provider name")


def _add_closeout_parser(sub: _SubParsers, project_state: _ProjectOptionParseState) -> None:
    p_closeout = sub.add_parser(
        "closeout",
        aliases=command_aliases("closeout"),
        help="Print M5A command closeout diagnostics",
        usage="closeout [<project_name> | --project <project_name> | --app-project DIRECTORY]",
    )
    _add_application_project_options(p_closeout, project_state=project_state, preserve_existing=True)
    p_closeout.add_argument(
        "closeout_project",
        metavar="project_name",
        nargs="?",
        default=None,
        action=_CloseoutProjectNameAction,
        project_state=project_state,
        help="Optional project name",
    )
    p_closeout.set_defaults(**{_FINISH_DEST: _resolve_closeout_project})


# In the order the top-level help lists the commands.
_SUBCOMMAND_BUILDERS: tuple[Callable[[_SubParsers, _ProjectOptionParseState], None], ...] = (
    _add_patch_review_parsers,
    _add_terminal_parser,
    _add_db_parser,
    _add_project_inspection_parsers,
    _add_a2ui_parser,
    _add_registry_parser,
    _add_closeout_parser,
)


def _build_parser(project_state: _ProjectOptionParseState) -> argparse.ArgumentParser:
    parser = _CLIArgumentParser(prog="exegesis")
    sub = parser.add_subparsers(dest="command", required=True)
    for add_subcommand in _SUBCOMMAND_BUILDERS:
        add_subcommand(sub, project_state)
    return parser


def parse_args(argv: list[str] | None = None) -> CLIArgs:
    raw_argv = _normalize_argv(argv)
    project_state = _ProjectOptionParseState()
    parser = _build_parser(project_state)
    ns = parser.parse_args(raw_argv or ["--help"])
    finish: _FinishStep | None = getattr(ns, _FINISH_DEST, None)
    if finish is not None:
        finish(parser, ns, project_state)
    # normalize_command_argv has already replaced an alias in the first
    # token by its command's name; the aliases given to add_parser only
    # list the alternative names in the help text.
    return CLIArgs(
        command=str(ns.command),
        **{name: getattr(ns, name) for name in _CLI_ARGS_FIELDS if hasattr(ns, name)},
    )
