"""Canonical CLI command helpers for the engine API surface."""

from exegesis_engine.api.commands import command_lookup as _command_lookup
from exegesis_engine.api.commands.command_lookup import *  # noqa: F401,F403
# The validating canonical_command replaces the lookup's under the same name.
from exegesis_engine.api.commands.canonical import canonical_command  # noqa: F401
from exegesis_engine.api.commands.diff_preview import (  # noqa: F401
    DiffPreviewInput,
    PatchApplyInput,
    PatchRejectInput,
    run_diff_preview,
    run_patch_apply,
    run_patch_reject,
)
from exegesis_engine.api.commands.engine_stubs import (  # noqa: F401
    CloseoutInput,
    IndexingStatusInput,
    IndexingStatusResult,
    run_indexing_status,
    DbInput,
    DbResult,
    run_db,
    ProvenanceInput,
    ProvenanceResult,
    run_provenance,
    SupportBundleInput,
    SupportBundleResult,
    run_support_bundle,
    A2uiInput,
    A2uiResult,
    run_a2ui,
    RegistryInput,
    RegistryResult,
    run_registry,
)


# Further public names resolve to their defining module on first access.
_LAZY_EXPORTS = {
    'A2UI_BLOCKER_STEP': ('exegesis_engine.api.commands.engine_stubs', 'A2UI_BLOCKER_STEP'),
    'DB_BLOCKER_STEP': ('exegesis_engine.api.commands.engine_stubs', 'DB_BLOCKER_STEP'),
    'ENGINE_LOOP_NOT_WIRED': ('exegesis_engine.api.commands.engine_stubs', 'ENGINE_LOOP_NOT_WIRED'),
    'EXPORT_HANDOFF_BLOCKER_STEP': ('exegesis_engine.api.commands.engine_stubs', 'EXPORT_HANDOFF_BLOCKER_STEP'),
    'ExportHandoffInput': ('exegesis_engine.api.commands.engine_stubs', 'ExportHandoffInput'),
    'ExportHandoffResult': ('exegesis_engine.api.commands.engine_stubs', 'ExportHandoffResult'),
    'PROVENANCE_BLOCKER_STEP': ('exegesis_engine.api.commands.engine_stubs', 'PROVENANCE_BLOCKER_STEP'),
    'REGISTRY_BLOCKER_STEP': ('exegesis_engine.api.commands.engine_stubs', 'REGISTRY_BLOCKER_STEP'),
    'SUPPORT_BUNDLE_BLOCKER_STEP': ('exegesis_engine.api.commands.engine_stubs', 'SUPPORT_BUNDLE_BLOCKER_STEP'),
    'run_export_handoff': ('exegesis_engine.api.commands.engine_stubs', 'run_export_handoff'),
}


_EAGER_EXPORTS = (
    "canonical_command",
    "DiffPreviewInput",
    "PatchApplyInput",
    "PatchRejectInput",
    "run_diff_preview",
    "run_patch_apply",
    "run_patch_reject",
    "CloseoutInput",
    "IndexingStatusInput",
    "IndexingStatusResult",
    "run_indexing_status",
    "DbInput",
    "DbResult",
    "run_db",
    "ProvenanceInput",
    "ProvenanceResult",
    "run_provenance",
    "SupportBundleInput",
    "SupportBundleResult",
    "run_support_bundle",
    "A2uiInput",
    "A2uiResult",
    "run_a2ui",
    "RegistryInput",
    "RegistryResult",
    "run_registry",
)

# The package surface: the command-name lookups, the names imported above, and
# the lazily resolved names.
__all__ = sorted({*_command_lookup.__all__, *_EAGER_EXPORTS, *_LAZY_EXPORTS})


def __getattr__(name: str):
    from importlib import import_module
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(name)
    module, symbol = target
    value = getattr(import_module(module), symbol)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))
