"""Serialize shared provider tool specifications for each provider."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from exegesis_shared.contracts.app_action_registry import ProviderToolSpec


def mistral_tools_from_specs(specs: tuple[ProviderToolSpec, ...] | list[ProviderToolSpec]) -> list[dict[str, Any]]:
    return [_openai_compatible_tool(spec) for spec in specs]


def openai_tools_from_specs(specs: tuple[ProviderToolSpec, ...] | list[ProviderToolSpec]) -> list[dict[str, Any]]:
    return [_openai_compatible_tool(spec) for spec in specs]


def claude_tools_from_specs(specs: tuple[ProviderToolSpec, ...] | list[ProviderToolSpec]) -> list[dict[str, Any]]:
    return [
        {
            "name": spec.name,
            "description": spec.description,
            "input_schema": deepcopy(spec.parameters),
        }
        for spec in specs
    ]


def google_tools_from_specs(specs: tuple[ProviderToolSpec, ...] | list[ProviderToolSpec]) -> list[dict[str, Any]]:
    declarations = [
        {
            "name": spec.name,
            "description": spec.description,
            "parameters": _google_schema(deepcopy(spec.parameters)),
        }
        for spec in specs
    ]
    return [{"function_declarations": declarations}] if declarations else []


def _openai_compatible_tool(spec: ProviderToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": spec.name,
            "description": spec.description,
            "parameters": deepcopy(spec.parameters),
        },
    }


def _google_schema(schema: object) -> object:
    if isinstance(schema, dict):
        return {
            key: _google_schema(value)
            for key, value in schema.items()
            if key not in {"additionalProperties", "$schema", "unevaluatedProperties"}
        }
    if isinstance(schema, list):
        return [_google_schema(item) for item in schema]
    return schema


__all__ = [
    "claude_tools_from_specs",
    "google_tools_from_specs",
    "mistral_tools_from_specs",
    "openai_tools_from_specs",
]
