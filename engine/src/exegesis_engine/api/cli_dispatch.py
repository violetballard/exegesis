"""Run a parsed command line: one handler per command, each taking the record.

``api/cli.py`` turns the argv into one ``CLIArgs`` record. Each handler here
reads the fields its own command declares and passes them to that command's
runner, so a new command is one handler and one table entry, and the fields a
command reads sit next to the runner that receives them.

``dispatch_cli`` requires an entry in ``CLI_COMMAND_HANDLERS``. The parser
handles bare invocations by printing help before dispatch.

The runners are imported into this module by name, so a test replaces a
runner here with ``unittest.mock.patch.object(cli_dispatch, "run_...")``.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType

from exegesis_engine.api.cli import CLIArgs
from exegesis_engine.api.runtime_commands import (
    run_a2ui_command,
    run_db_command,
    run_diff_preview_command,
    run_indexing_status_command,
    run_m5a_closeout_command,
    run_patch_apply_command,
    run_patch_reject_command,
    run_provenance_command,
    run_registry_command,
    run_support_bundle_command,
    run_terminal_command,
)

CommandHandler = Callable[[CLIArgs], int]


def _run_diff_preview(cli: CLIArgs) -> int:
    return run_diff_preview_command(
        original=cli.original,
        proposed=cli.proposed,
        action=cli.diff_preview_action,
    )


def _run_patch_apply(cli: CLIArgs) -> int:
    return run_patch_apply_command(original=cli.original, proposed=cli.proposed)


def _run_patch_reject(cli: CLIArgs) -> int:
    return run_patch_reject_command(original=cli.original, proposed=cli.proposed)


def _run_terminal(cli: CLIArgs) -> int:
    return run_terminal_command(
        operation_kind=cli.terminal_operation_kind,
        message=cli.terminal_message,
        section_type=cli.terminal_section_type,
        user_intent=cli.terminal_user_intent,
        input_tokens=cli.terminal_input_tokens,
        constraints_count=cli.terminal_constraints_count,
        requires_multi_step_tools=cli.terminal_requires_multi_step_tools,
        sku_gb=cli.terminal_sku_gb,
        qwen_available=cli.terminal_qwen_available,
        runtime_supports_qwen=cli.terminal_runtime_supports_qwen,
    )


def _run_db(cli: CLIArgs) -> int:
    return run_db_command(
        project_name=cli.project,
        action=cli.db_action,
        document_id=cli.db_exact_document_id,
        document_label=cli.db_document_id,
        content=cli.db_content,
        label=cli.db_label,
        confirm=cli.db_confirm,
        limit=cli.db_limit,
        with_content=cli.db_with_content,
        application_project=cli.application_project,
    )


def _run_indexing_status(cli: CLIArgs) -> int:
    return run_indexing_status_command(project_name=cli.project, application_project=cli.application_project)


def _run_provenance(cli: CLIArgs) -> int:
    return run_provenance_command(
        event_id=cli.event_id, project_name=cli.project, application_project=cli.application_project,
    )


def _run_support_bundle(cli: CLIArgs) -> int:
    return run_support_bundle_command(
        output_path=cli.output_path,
        project_name=cli.project,
        sources=cli.support_bundle_sources,
        application_project=cli.application_project,
    )


def _run_a2ui(cli: CLIArgs) -> int:
    # "list" filters by promotion status; the review actions take a review status.
    status = cli.a2ui_promotion_status if cli.a2ui_action == "list" else cli.a2ui_review_status
    return run_a2ui_command(
        action=cli.a2ui_action,
        file=cli.a2ui_file,
        id=cli.a2ui_id,
        output_path=cli.output_path,
        status=status,
        actor=cli.a2ui_actor,
        project_name=cli.project,
        application_project=cli.application_project,
    )


def _run_registry(cli: CLIArgs) -> int:
    return run_registry_command(
        action=cli.registry_action,
        provider=cli.registry_provider,
    )


def _run_closeout(cli: CLIArgs) -> int:
    return run_m5a_closeout_command(project_name=cli.project, application_project=cli.application_project)


# Keyed by the command name ``parse_args`` records; it has already replaced
# an alias by its command's name.
CLI_COMMAND_HANDLERS: Mapping[str, CommandHandler] = MappingProxyType(
    {
        "diff-preview": _run_diff_preview,
        "patch-apply": _run_patch_apply,
        "patch-reject": _run_patch_reject,
        "terminal": _run_terminal,
        "db": _run_db,
        "indexing-status": _run_indexing_status,
        "provenance": _run_provenance,
        "support-bundle": _run_support_bundle,
        "a2ui": _run_a2ui,
        "registry": _run_registry,
        "closeout": _run_closeout,
    }
)


def dispatch_cli(cli: CLIArgs) -> int:
    """Run the command ``cli`` names and return its exit code."""
    handler = CLI_COMMAND_HANDLERS.get(cli.command)
    if handler is None:
        raise ValueError("unsupported CLI command")
    return handler(cli)
