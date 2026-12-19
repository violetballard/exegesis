"""Canonical Exegesis values and storage services; no plaintext-store API."""
from importlib import import_module

_EXPORTS = {
    'VaultService': 'exegesis_engine.storage.vault',
    'VaultState': 'exegesis_engine.storage.vault',
    'validate_project_name': 'exegesis_engine.storage._project_name',
    'ProjectItem': 'exegesis_engine.storage.project_store',
    'ProjectStore': 'exegesis_engine.storage.project_store',
    'TrustStoreDB': 'exegesis_engine.storage.sqlite_store',
    'CONTEXT_ELIGIBLE_BASKET_LIFECYCLE_STATUSES': 'exegesis_engine.storage._store_vocabulary',
    'CONTEXT_ELIGIBLE_DOCUMENT_DELETION_STATES': 'exegesis_engine.storage._store_vocabulary',
    'redact_support_bundle_data': 'exegesis_engine.storage.redaction',
}
__all__ = list(_EXPORTS)


def __getattr__(name: str):
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(name)
    value = getattr(import_module(target), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
