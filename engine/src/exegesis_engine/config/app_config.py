from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


_SAFE_PROJECT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class AppConfig:
    app_name: str
    app_data_dir: Path
    default_project_name: str


def validate_project_name(raw: object) -> str:
    """Validate a project name with the storage layer's rules.

    The engine commands build vault paths from this name, so the vault's
    validator decides: a name is returned unchanged or refused, never trimmed
    into a different project. A refusal is reported with a reason a command
    line can show.
    """
    from exegesis_engine.storage.vault import validate_project_name as validate_vault_project_name

    try:
        return validate_vault_project_name(raw)
    except ValueError as exc:
        raise ValueError(_project_name_refusal_reason(raw)) from exc


def _project_name_refusal_reason(raw: object) -> str:
    """Describe why the vault refused ``raw``; the vault alone decides whether it does."""
    from exegesis_engine.storage._corrupt_artifacts import is_reserved_windows_device_base

    if not isinstance(raw, str):
        return "project name must be a string"
    name = str(raw)
    if len(name) > 255:
        return "project name must not exceed 255 characters"
    if name != name.strip():
        return "project name must not start or end with whitespace"
    if not name:
        return "project name must not be empty"
    if name in {".", ".."}:
        return "project name must not be '.' or '..'"
    if "/" in name or "\\" in name:
        return "project name must not include path separators"
    if name.startswith(".") or name.endswith("."):
        return "project name must not start or end with '.'"
    if not _SAFE_PROJECT_RE.fullmatch(name):
        return "project name may contain only letters, numbers, '.', '_' or '-'"
    if is_reserved_windows_device_base(name):
        return "project name must not be a reserved device name"
    if not any(character.isalnum() for character in name):
        return "project name must contain a letter or number"
    return "project name is invalid"


def _source_checkout_root() -> Path | None:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "engine").is_dir():
            return parent
    return None


def _default_app_data_dir() -> Path:
    """Return where the engine commands keep project data.

    A source checkout keeps it inside the checkout. Anywhere else it lives in
    the per-user Exegesis support directory, so the location never depends on
    the directory the process was started from.
    """
    checkout_root = _source_checkout_root()
    if checkout_root is not None:
        return checkout_root / ".local_app_data" / "exegesis"
    from exegesis_engine.rag.downloader import default_app_support_dir

    return default_app_support_dir().resolve() / "engine-cli"


def default_config() -> AppConfig:
    return AppConfig(
        app_name="Exegesis",
        app_data_dir=_default_app_data_dir(),
        default_project_name="default-project",
    )


__all__ = ["AppConfig", "default_config", "validate_project_name"]
