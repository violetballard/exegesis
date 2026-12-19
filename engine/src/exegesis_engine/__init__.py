"""Re-exports of the canonical engine API, resolved on first attribute access.

Importing ``exegesis_engine`` or one of its subpackages (for example
``exegesis_engine.storage``) does not import ``exegesis_engine.api``. The first
access to a name in ``_EXPORTS`` imports the module that defines it.
"""

from importlib import import_module

_EXPORTS = {
    "CLIArgs": "exegesis_engine.api.cli",
    "parse_args": "exegesis_engine.api.cli",
    "ExegesisAppService": "exegesis_engine.api.app_service",
}

__all__ = [
    "CLIArgs",
    "ExegesisAppService",
    "parse_args",
]


def __getattr__(name: str):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
