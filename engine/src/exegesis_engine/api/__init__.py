"""Engine API surface, loaded lazily like the top-level package.

Importing a module below ``exegesis_engine.api`` (a command helper, say) does
not import the application service; each name below is imported from its
defining module on first access.
"""

from importlib import import_module

_ENGINE_STUBS = "exegesis_engine.api.commands.engine_stubs"
_RUNTIME_COMMANDS = "exegesis_engine.api.runtime_commands"
_APP_SERVICE = "exegesis_engine.api.app_service"
_PATCH_RESULTS = "exegesis_engine.api.patch_results"
_STATE_MODELS = "exegesis_engine.state.models"
_EXECUTOR = "exegesis_engine.workflow.executor.executor"

_EXPORTS = {
    "A2uiInput": _ENGINE_STUBS,
    "A2uiResult": _ENGINE_STUBS,
    "AppState": _STATE_MODELS,
    "AuditEvent": "exegesis_engine.audit.event_log",
    "BasketItem": _STATE_MODELS,
    "CLIArgs": "exegesis_engine.api.cli",
    "CloseoutInput": _ENGINE_STUBS,
    "DbInput": _ENGINE_STUBS,
    "DbResult": _ENGINE_STUBS,
    "DocumentSnapshot": _STATE_MODELS,
    "DocumentState": _STATE_MODELS,
    "ExegesisAppService": _APP_SERVICE,
    "IndexingStatusInput": _ENGINE_STUBS,
    "IndexingStatusResult": _ENGINE_STUBS,
    "PatchPreview": _PATCH_RESULTS,
    "PatchPreviewResolutionSnapshot": _PATCH_RESULTS,
    "PatchProposal": "exegesis_engine.patches.patch_model",
    "PatchResolution": _PATCH_RESULTS,
    "PatchResolutionSnapshot": _PATCH_RESULTS,
    "ProjectItem": _STATE_MODELS,
    "ProjectState": _STATE_MODELS,
    "ProvenanceInput": _ENGINE_STUBS,
    "ProvenanceResult": _ENGINE_STUBS,
    "RegistryInput": _ENGINE_STUBS,
    "RegistryResult": _ENGINE_STUBS,
    "SupportBundleInput": _ENGINE_STUBS,
    "SupportBundleResult": _ENGINE_STUBS,
    "WorkflowCard": _STATE_MODELS,
    "apply_block_insertion": "exegesis_engine.patches.patch_service",
    "is_model_or_provider_source": _EXECUTOR,
    "is_trusted_confirmation_source": _EXECUTOR,
    "parse_args": "exegesis_engine.api.cli",
    "redact_a2ui_candidate": "exegesis_engine.api.commands.a2ui_command",
    "run_a2ui": _ENGINE_STUBS,
    "run_db": _ENGINE_STUBS,
    "run_diff_preview_command": _RUNTIME_COMMANDS,
    "run_indexing_status": _ENGINE_STUBS,
    "run_indexing_status_command": _RUNTIME_COMMANDS,
    "run_provenance": _ENGINE_STUBS,
    "run_registry": _ENGINE_STUBS,
    "run_support_bundle": _ENGINE_STUBS,
    "run_terminal_command": _RUNTIME_COMMANDS,
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
