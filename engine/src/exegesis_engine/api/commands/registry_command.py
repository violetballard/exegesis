"""Inspect the shared AppAction registry from the engine CLI.

Its input, result and run_registry are re-exported from engine_stubs;
run_registry_command, the entry the process uses, is re-exported from
api.runtime_commands with the other command handlers.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from exegesis_engine.api.commands._field_checks import (
    optional_text,
    require_bool,
    require_text,
)
from exegesis_engine.api.commands.command_output import write_command_output


REGISTRY_BLOCKER_STEP = "registry-diagnostics"


@dataclass(frozen=True)
class RegistryInput:
    action: str
    provider: str | None = None

    def __post_init__(self) -> None:
        require_text(self.action, "action")
        optional_text(self.provider, "provider")


@dataclass(frozen=True)
class RegistryResult:
    ready: bool
    action: str
    provider: str | None
    blocker_step: str
    blocker_reason: str = ""
    output_text: str = ""

    def __post_init__(self) -> None:
        require_bool(self.ready, "ready")
        require_text(self.action, "action")


def run_registry(payload: RegistryInput) -> RegistryResult:
    """Run AppAction registry inspection.

    The result carries the text the command computes; nothing is read back
    from the process's standard output, so what another thread prints during
    the call is neither captured into the result nor lost.
    """
    code, output = _registry_command_output(action=payload.action, provider=payload.provider)

    if code != 0:
        return RegistryResult(
            ready=False,
            action=payload.action,
            provider=payload.provider,
            blocker_step=REGISTRY_BLOCKER_STEP,
            blocker_reason=output.strip() or "registry command failed",
        )
    return RegistryResult(
        ready=True,
        action=payload.action,
        provider=payload.provider,
        blocker_step=REGISTRY_BLOCKER_STEP,
        output_text=output,
    )


def run_registry_command(
    *,
    action: str | None,
    provider: str | None = None,
) -> int:
    """Print the registry command's text and return its exit code."""
    code, output = _registry_command_output(action=action, provider=provider)
    write_command_output(output)
    return code


def _registry_command_output(
    *,
    action: str | None,
    provider: str | None = None,
) -> tuple[int, str]:
    """Return the registry command's exit code and the text it answers with.

    Every failure, a missing action included, is one line and exit code 1.
    The command loads the shared AppAction registry when it runs.
    """
    if action is None:
        return 1, "Registry command failed: action is required for registry\n"

    try:
        from exegesis_shared.contracts.app_action_registry import (
            app_action_specs,
            provider_tool_specs,
            validate_app_action_registry,
        )
        from exegesis_shared.contracts.provider_tool_serializers import (
            claude_tools_from_specs,
            google_tools_from_specs,
            mistral_tools_from_specs,
            openai_tools_from_specs,
        )
    except ImportError:
        return 1, "Failed to import AppAction registry\n"

    provider_tools = {
        "openai": openai_tools_from_specs,
        "claude": claude_tools_from_specs,
        "google": google_tools_from_specs,
        "mistral": mistral_tools_from_specs,
    }

    try:
        if action == "list":
            res = [
                {
                    "id": spec.id,
                    "label": spec.label,
                    "category": spec.category,
                    "safety": spec.safety,
                    "tool_visible": spec.tool_visible,
                    "palette_visible": spec.palette_visible,
                }
                for spec in app_action_specs(include_local_developer=True)
            ]
            return 0, json.dumps(res, indent=2) + "\n"

        if action == "validate":
            try:
                validate_app_action_registry()
            except Exception:
                return 1, "AppAction registry validation failed\n"
            return 0, "AppAction registry validated successfully.\n"

        if action == "tools":
            if provider is None:
                return 1, "Registry command failed: provider is required for registry tools\n"

            tools = provider_tool_specs()
            if provider == "normalized":
                res = [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                        "safety": tool.safety,
                        "action_id": tool.action_id,
                    }
                    for tool in tools
                ]
                return 0, json.dumps(res, indent=2) + "\n"
            if provider in provider_tools:
                return 0, json.dumps(provider_tools[provider](tools), indent=2) + "\n"
            return 1, f"Registry command failed: unknown provider: {provider}\n"
        return 1, f"Registry command failed: unknown registry action: {action}\n"
    except Exception:
        return 1, "Registry command failed\n"
