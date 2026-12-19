from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from threading import RLock

_SETTINGS_LOCK = RLock()


LOCAL_DEVELOPER_ENV = "EXEGESIS_TEXTUAL_LOCAL_DEVELOPER"
RELEASE_MODE_ENV = "EXEGESIS_TEXTUAL_RELEASE_MODE"
TEXTUAL_SETTINGS_PATH_ENV = "EXEGESIS_TEXTUAL_SETTINGS_PATH"
DEVELOPER_PREVIEW_PROFILE_ENV = "EXEGESIS_DEVELOPER_PREVIEW_PROFILE"
CONFIDENTIALITY_NON_CONFIDENTIAL = "non_confidential"
CONFIDENTIALITY_CONFIDENTIAL = "confidential"
CONFIDENTIALITY_VALUES = (CONFIDENTIALITY_NON_CONFIDENTIAL, CONFIDENTIALITY_CONFIDENTIAL)
STOCK_FIXTURE_DISPLAY_NAME = "SQLite Stock Test"


@dataclass(frozen=True)
class ProjectRecord:
    name: str
    slug: str
    confidentiality: str = CONFIDENTIALITY_NON_CONFIDENTIAL

    @property
    def display_label(self) -> str:
        expected_slug = safe_project_dir_name(self.name)
        base = self.name if self.slug == expected_slug else f"{self.name} ({self.slug})"
        tag = "[Confidential]" if self.confidentiality == CONFIDENTIALITY_CONFIDENTIAL else "[Non-Confidential]"
        return f"{base} {tag}"

    @property
    def is_confidential(self) -> bool:
        return self.confidentiality == CONFIDENTIALITY_CONFIDENTIAL


def normalize_project_confidentiality(raw: object) -> str:
    return raw if isinstance(raw, str) and raw in CONFIDENTIALITY_VALUES else CONFIDENTIALITY_NON_CONFIDENTIAL


def textual_repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def textual_projects_dir(repo_root: Path | None = None) -> Path:
    env_value = os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR")
    if env_value:
        return Path(env_value).expanduser()
    configured = _textual_settings_projects_dir(repo_root or textual_repo_root())
    if configured:
        return configured
    preview = developer_preview_profile()
    if preview is not None:
        return preview / "projects"
    profile = first_run_test_profile(repo_root)
    if profile:
        return profile[0] / "projects"
    if is_release_mode():
        return Path.home() / "Documents" / "Exegesis"
    return Path.home() / "exegesis"


def is_local_developer_mode() -> bool:
    return os.environ.get(LOCAL_DEVELOPER_ENV) == "1" and not is_release_mode()


def is_release_mode() -> bool:
    return os.environ.get(RELEASE_MODE_ENV) == "1"


def developer_preview_profile() -> Path | None:
    """Locate an explicit macOS Developer preview profile, separate from the normal launch."""
    profile = os.environ.get(DEVELOPER_PREVIEW_PROFILE_ENV)
    if profile is None:
        return None
    if sys.platform != "darwin" or not is_release_mode() or not re.fullmatch(r"[0-9a-f]{32}", profile):
        raise ValueError("Invalid macOS Developer preview profile.")
    base = Path.home() / "Library" / "Application Support" / "Exegesis" / "Developer Preview Profiles"
    root = base / profile
    if root.is_symlink() or base.is_symlink():
        raise ValueError("Invalid macOS Developer preview profile directory.")
    return root


def is_prepared_stock_fixture(project_root: Path, repo_root: Path) -> bool:
    """Match the Developer fixture target selected by the stock reset workflow."""
    if not is_local_developer_mode():
        return False
    state_path = repo_root / ".codex/shell/stock-fixture/state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        return Path(state["target"]).resolve() == project_root.resolve()
    except (OSError, ValueError, KeyError, TypeError):
        return False


def first_run_test_profile(repo_root: Path | None = None) -> tuple[Path, bool] | None:
    """Developer-only session selection; malformed markers fail closed."""
    if not is_local_developer_mode():
        return None
    base = (repo_root or textual_repo_root()) / ".codex/shell/first-run-tests"
    marker = base / "active.json"
    if marker.is_symlink():
        raise ValueError("Invalid first-run test profile.")
    if not marker.exists():
        return None
    try:
        raw = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("Invalid first-run test profile.") from exc
    if not isinstance(raw, dict):
        raise ValueError("Invalid first-run test profile.")
    session = raw.get("session", "")
    if not isinstance(session, str) or len(session) != 32 or any(c not in "0123456789abcdef" for c in session):
        raise ValueError("Invalid first-run test session.")
    root = base / session
    if any(p.is_symlink() for p in (marker, root, *root.parents)) or raw.get("cache") not in {"warm", "cold"}:
        raise ValueError("Invalid first-run test profile.")
    return root, raw["cache"] == "cold"


def textual_settings_path(repo_root: Path | None = None) -> Path:
    preview = developer_preview_profile()
    if preview is not None:
        return preview / "settings.json"
    override = os.environ.get(TEXTUAL_SETTINGS_PATH_ENV)
    if override:
        return Path(override).expanduser()
    profile = first_run_test_profile(repo_root)
    if profile:
        return profile[0] / "settings.json"
    if is_local_developer_mode():
        return (repo_root or textual_repo_root()) / ".codex" / "shell" / "settings.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Exegesis" / "settings.json"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata).expanduser() if appdata else Path.home() / "AppData" / "Roaming"
        return base / "Exegesis" / "settings.json"
    return Path.home() / ".config" / "Exegesis" / "settings.json"


def load_textual_settings(repo_root: Path | None = None) -> dict[str, object]:
    try:
        raw = json.loads(textual_settings_path(repo_root).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def save_textual_settings(settings: dict[str, object], repo_root: Path | None = None) -> None:
    settings_path = textual_settings_path(repo_root)
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    with _SETTINGS_LOCK:
        fd, name = tempfile.mkstemp(prefix=".settings-", dir=settings_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps(settings, indent=2, sort_keys=True, allow_nan=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, settings_path)
        finally:
            if os.path.exists(name):
                os.unlink(name)


def update_textual_settings(values: dict[str, object], repo_root: Path | None = None) -> None:
    """Serialize app-owned read/modify/write updates across background tasks."""
    with _SETTINGS_LOCK:
        settings = load_textual_settings(repo_root)
        settings.update(values)
        save_textual_settings(settings, repo_root)


def textual_cache_dir(repo_root: Path | None = None) -> Path:
    profile = first_run_test_profile(repo_root)
    if profile and profile[1]:
        return profile[0] / "cache"
    if is_local_developer_mode():
        return (repo_root or textual_repo_root()) / ".codex" / "shell" / "cache"
    return textual_settings_path(repo_root).parent / "cache"


def _textual_settings_projects_dir(repo_root: Path) -> Path | None:
    raw = load_textual_settings(repo_root)
    projects_dir = raw.get("projects_dir")
    if not isinstance(projects_dir, str) or not projects_dir.strip():
        return None
    return Path(projects_dir).expanduser()


def save_textual_projects_dir(projects_dir: Path, repo_root: Path | None = None) -> None:
    update_textual_settings(
        {"projects_dir": str(projects_dir.expanduser().resolve())},
        repo_root or textual_repo_root(),
    )


def textual_last_project_name(repo_root: Path | None = None) -> str | None:
    if os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR"):
        return None
    value = load_textual_settings(repo_root or textual_repo_root()).get("last_project_name")
    return value if isinstance(value, str) and value.strip() else None


def save_textual_last_project_name(project_name: str, repo_root: Path | None = None) -> None:
    if os.environ.get("EXEGESIS_TEXTUAL_PROJECTS_DIR"):
        return
    update_textual_settings({"last_project_name": project_name}, repo_root or textual_repo_root())


def project_rename_name_error(value: str) -> str | None:
    name = value.strip()
    if not name:
        return "Enter a project name."
    if name in {".", ".."} or "\x00" in name:
        return "Enter a valid project name."
    if "/" in name or "\\" in name:
        return "Project names can't contain slashes or backslashes."
    return None


def safe_project_dir_name(project_name: str) -> str:
    safe = "".join(char.lower() if char.isalnum() else "-" for char in project_name).strip("-")
    return safe or "untitled-project"


# Folder-path resolution inside one document category. These helpers are pure:
# the caller supplies the category's top-level folder name and how to look up
# existing folders, so the rules can be tested without a shell or a project.

def safe_folder_path(folder: str | Path | None) -> Path:
    """Return a relative folder path with traversal parts and unsafe characters removed."""
    if folder is None:
        return Path("")
    raw = str(folder).strip().strip("/")
    if not raw or raw == ".":
        return Path("")
    parts: list[str] = []
    for part in Path(raw).parts:
        if part in {"", ".", ".."}:
            continue
        safe = re.sub(r"[^A-Za-z0-9._ -]+", "-", part).strip(" .-_")
        if safe:
            parts.append(safe)
    return Path(*parts) if parts else Path("")


def folder_path_has_suffix(folder_path: Path, suffix: Path) -> bool:
    folder_parts = folder_path.parts
    suffix_parts = suffix.parts
    return bool(
        folder_parts
        and suffix_parts
        and len(suffix_parts) <= len(folder_parts)
        and folder_parts[-len(suffix_parts) :] == suffix_parts
    )


def has_category_path_prefix(category_root: str, path: Path) -> bool:
    """True when ``path`` starts with the category's own top-level folder name."""
    return bool(path.parts and path.parts[0].casefold() == category_root.casefold())


def resolve_model_document_folder_path(
    requested_folder: object | None,
    *,
    category_root: str,
    selected_folder: str,
    folder_exists: Callable[[Path], bool],
) -> str:
    """Resolve a model-supplied folder hint without accidentally nesting the active folder.

    ``selected_folder`` is the folder selected in the project browser, relative
    to the category root. ``folder_exists`` answers whether a relative folder
    already exists in the category; it is consulted only when a rule needs it.
    """
    selected = safe_folder_path(selected_folder)
    if requested_folder is None:
        return selected.as_posix()
    requested = safe_folder_path(str(requested_folder))
    if has_category_path_prefix(category_root, requested):
        if folder_exists(requested):
            return requested.as_posix()
        requested = Path(*requested.parts[1:])
    if not requested.parts:
        return ""
    if selected.parts and folder_path_has_suffix(selected, requested):
        return selected.as_posix()
    if selected.parts and requested.parts and requested.parts[0] == selected.parts[0]:
        return requested.as_posix()
    if (
        selected.parts
        and len(requested.parts) == 1
        and folder_exists(selected / requested)
        and not folder_exists(requested)
    ):
        return (selected / requested).as_posix()
    return requested.as_posix()


def resolve_model_move_folder(requested_folder: object, *, category_root: str, folders: Collection[str]) -> str:
    """Resolve a move destination against ``folders``, the folders already in the category.

    Raises ValueError when the destination is not exactly one existing folder.
    """
    raw = str(requested_folder).strip()
    requested = safe_folder_path(raw)
    if not raw:
        return ""
    if not requested.parts:
        raise ValueError("Choose an existing destination folder in this document's category.")
    if requested.as_posix() in folders:
        return requested.as_posix()
    if has_category_path_prefix(category_root, requested):
        relative = Path(*requested.parts[1:])
        if not relative.parts:
            return ""
        if relative.as_posix() in folders:
            return relative.as_posix()
    elif len(requested.parts) == 1:
        matches = [folder for folder in folders if Path(folder).name == requested.name]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise ValueError("More than one folder has that name. Specify its full path.")
    raise ValueError("Choose an existing destination folder in this document's category.")


def resolve_model_folder_creation_path(
    name: str,
    parent_folder: object | None = None,
    *,
    category_root: str,
    selected_folder: Callable[[], str],
    folder_exists: Callable[[Path], bool],
) -> Path:
    """Resolve where a model-requested new folder goes, relative to the category root.

    ``selected_folder`` is called only when no explicit parent is given.
    """
    requested = safe_folder_path(name)
    if (
        len(requested.parts) > 1
        and has_category_path_prefix(category_root, requested)
        and not folder_exists(requested.parent)
    ):
        requested = Path(*requested.parts[1:])
    if not requested.parts:
        return Path("")
    if parent_folder is None or not str(parent_folder).strip():
        parent = safe_folder_path(selected_folder())
        explicit_parent = False
    else:
        parent = safe_folder_path(str(parent_folder))
        if has_category_path_prefix(category_root, parent) and not folder_exists(parent):
            parent = Path(*parent.parts[1:])
        explicit_parent = True
    if parent.parts and folder_path_has_suffix(parent, requested):
        return parent
    if parent.parts and requested.parts and requested.parts[0] == parent.parts[0]:
        return requested
    if not explicit_parent and len(requested.parts) > 1:
        return requested
    return safe_folder_path(parent / requested)
