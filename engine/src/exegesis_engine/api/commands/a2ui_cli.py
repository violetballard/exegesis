"""The module entry point's ``a2ui`` runner: the terminal rendering of ``run_a2ui``.

``run_a2ui_command`` builds ``A2uiInput`` from the values ``cli.parse_args``
parsed, runs it, and prints one answer per requested action. An explicitly
named project must exist for candidate listing. The rendering
boundary fails closed on its own: a ``show`` prints only a review-safe
redacted bundle and an ``export`` only a complete receipt, whatever the
result object claims.  ``runtime_commands`` re-exports it for the process
entry and existing callers.
"""

from __future__ import annotations

import json
from pathlib import Path

from exegesis_engine.api.commands.command_output import (
    write_command_output as _write_command_output,
)


def _strip_nonempty_str(value: str | None) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return value


def run_a2ui_command(
    *,
    action: str | None,
    file: str | None = None,
    id: str | None = None,
    output_path: str | None = None,
    status: str | None = None,
    actor: str | None = None,
    project_name: str | None = None,
    application_project: Path | None = None,
) -> int:
    if action is None:
        raise ValueError("action is required for a2ui")
    from exegesis_engine.api.commands.a2ui_command import (
        A2uiInput,
        _is_valid_a2ui_export_receipt,
        _is_review_safe_redacted_candidate_bundle,
        _run_a2ui,
        run_a2ui,
    )
    action = _strip_nonempty_str(action)
    try:
        payload = A2uiInput(
            action=action,  # type: ignore[arg-type]
            file=_strip_nonempty_str(file),
            id=_strip_nonempty_str(id),
            output_path=_strip_nonempty_str(output_path),
            status=_strip_nonempty_str(status),
            actor=actor,
            project_name=project_name,
            application_project=application_project,
        )
    except (TypeError, ValueError) as exc:
        _write_command_output(f"A2UI command failed: {exc}")
        return 1
    if action == "list" and payload.project_name is not None:
        result = _run_a2ui(payload, require_existing_project=True)
    else:
        result = run_a2ui(payload)
    if not result.ready:
        _write_command_output(result.blocker_reason)
        return 1

    # The requested action, rather than the result object's action field,
    # selects the rendering boundary.  Although normalized engine results are
    # frozen, a transport adapter or test double can still provide a forged
    # result object.  In particular, it must not turn a requested ``show``
    # into ``local-inspect`` and thereby bypass the review-safe grammar.
    if action == "list":
        ids = ", ".join(result.candidate_ids) if result.candidate_ids else "none"
        status_filter = f" with promotion_status={result.status}" if result.status else ""
        _write_command_output(f"A2UI local promotion candidates listed{status_filter}: {result.candidate_count} ({ids})")
    elif action == "validate":
        ids = ", ".join(result.candidate_ids)
        _write_command_output(f"A2UI local promotion candidates validated and stored: {ids}")
    elif action == "show":
        # The engine validates its redacted bundle before returning it, but the
        # terminal output boundary must independently fail closed.  This keeps
        # a malformed adapter, test double, or future result transport change
        # from rendering candidate-derived values in the default review path.
        if not _is_review_safe_redacted_candidate_bundle(result.review_payload):
            _write_command_output("A2UI review preview failed")
            return 1
        _write_command_output(json.dumps(result.review_payload, sort_keys=True, indent=2))
    elif action == "local-inspect":
        _write_command_output(json.dumps(result.review_payload, sort_keys=True, indent=2))
    elif action == "review":
        _write_command_output("A2UI local promotion candidate reviewed: redacted")
    elif action == "export":
        # A successful export is only review-safe when it carries the complete
        # receipt produced by the protected write path. ``A2uiResult`` checks
        # this when constructed, but a transport adapter or test double can
        # mutate results before they reach this renderer.
        if not _is_valid_a2ui_export_receipt(result):
            _write_command_output("A2UI candidate export receipt failed")
            return 1
        msg = (
            "A2UI local promotion candidate exported as a redacted review artifact to "
            f"{result.output_path}"
        )
        msg = (
            f"{msg} "
            "(review-safe artifact verified: "
            f"size={result.artifact_size_bytes} bytes, sha256={result.artifact_sha256})"
        )
        _write_command_output(msg)
    else:
        _write_command_output(f"A2UI local promotion candidates action: {action}")

    return 0
