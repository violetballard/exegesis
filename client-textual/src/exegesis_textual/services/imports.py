from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse


MARKDOWN_EXTENSIONS = {".md", ".markdown", ".mdown"}
_FORBIDDEN_FILENAME_CHARS = frozenset('<>:"|?*')
_WINDOWS_RESERVED_DEVICE_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
})


def _has_invalid_filename_chars(name: str) -> bool:
    """True when the name holds a control character or a character Windows forbids."""
    return any(ord(character) < 32 or ord(character) == 127 or character in _FORBIDDEN_FILENAME_CHARS for character in name)


def document_filename_error(value: str, *, name_kind: str = "file", default_suffix_bytes: int = 3) -> str | None:
    """Validate a leaf name, reserving space for an implied Markdown suffix."""
    name = value.strip()
    if not name:
        return f"Enter a {name_kind} name."
    if any(character in name for character in "/\\"):
        return f"Use a {name_kind} name, not a folder path."
    if _has_invalid_filename_chars(name):
        return f'{name_kind.capitalize()} names cannot contain control characters or < > : " | ? *.'
    if name.startswith(".") or name.endswith("."):
        return f"{name_kind.capitalize()} names cannot start or end with a period."
    stem = Path(name).stem
    if not stem.strip(" .-_"):
        return f"Enter a {name_kind} name with letters or numbers."
    if name.split(".")[0].upper() in _WINDOWS_RESERVED_DEVICE_NAMES:
        return "Choose a name other than a reserved device name."
    if len(name.encode("utf-8")) + (0 if Path(name).suffix else default_suffix_bytes) > 255:
        return f"Keep the {name_kind} name within 255 bytes."
    return None


def is_markdown_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in MARKDOWN_EXTENSIONS


def path_has_hidden_part(path: Path) -> bool:
    return any(part.startswith(".") for part in path.parts if part not in {"", path.anchor})


def is_safe_markdown_import_source(path: Path) -> bool:
    try:
        path = path.expanduser()
        if path.is_symlink() or path_has_hidden_part(path):
            return False
        resolved = path.expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    return is_markdown_file(resolved) and not path_has_hidden_part(resolved)


def import_source_path_error(path: Path, *, mode: str = "selected", source_root: Path | None = None) -> str | None:
    link_error = "Symbolic links cannot be imported. Select the original Markdown file."
    outside_error = "This file is outside the selected import folder. Choose the folder again."
    if mode not in {"selected", "folder_flat", "folder_tree"}:
        return outside_error
    try:
        path = path.expanduser().absolute()
        if path.is_symlink():
            return link_error
        # The picker emits physical paths; never follow a replacement parent alias.
        if mode == "selected" and path.resolve() != path:
            return "This file's folder changed. Select the files again."
        if mode in {"folder_flat", "folder_tree"}:
            if source_root is None:
                return outside_error
            root = source_root.expanduser().absolute()
            if root.is_symlink():
                return link_error
            if root.resolve() != root:
                return "This file's folder changed. Select the files again."
            if not path.is_relative_to(root) or not path.resolve().is_relative_to(root.resolve()):
                return outside_error
            if _has_symlink_parent_below(path, root):
                return link_error
    except (OSError, RuntimeError):
        return "This file could not be accessed. Check its location and try again."
    return None


def _has_symlink_parent_below(path: Path, root: Path) -> bool:
    """True when a folder between root and path (both absolute) is a symbolic link."""
    for parent in path.parents:
        if parent == root:
            return False
        if parent.is_symlink():
            return True
    return False


def _is_importable_folder_member(path: Path, root: Path) -> bool:
    """is_safe_markdown_import_source(path) and a clean folder_tree import_source_path_error.

    root is the already resolved, non-symlink folder being walked and path was
    found under it, so the root checks and the repeated lstat/realpath of the
    candidate are done once instead of once per check.
    """
    try:
        if path.is_symlink() or path_has_hidden_part(path):
            return False
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return False
    if not is_markdown_file(resolved) or path_has_hidden_part(resolved):
        return False
    try:
        # Comparing the candidate's real path with the fixed root catches a
        # root or ancestor swapped for a link mid-walk.
        return resolved.is_relative_to(root) and not _has_symlink_parent_below(path, root)
    except (OSError, RuntimeError):
        return False


def is_safe_external_link(href: str) -> bool:
    if not isinstance(href, str) or not href or any(ord(ch) <= 32 or ord(ch) == 127 or ch == "\\" for ch in href):
        return False
    parsed = urlparse(href)
    if parsed.scheme in {"http", "https"}:
        try:
            port = parsed.port
        except ValueError:
            return False
        if port is not None and port < 1:
            return False
        return bool(parsed.hostname) and "@" not in parsed.netloc
    if parsed.scheme == "file":
        return (
            parsed.netloc in {"", "localhost"}
            and bool(parsed.path)
            and not parsed.path.startswith("//")
            and not parsed.params
            and not parsed.query
            and not parsed.fragment
        )
    return False


def browseable_import_entries(directory: Path, query: str = "") -> list[Path]:
    try:
        entries = [
            entry
            for entry in directory.iterdir()
            if not entry.name.startswith(".") and not entry.is_symlink() and (entry.is_dir() or is_markdown_file(entry))
        ]
    except OSError:
        return []
    normalized_query = query.strip().casefold()
    if normalized_query:
        entries = [entry for entry in entries if normalized_query in entry.name.casefold()]
    return sorted(entries, key=lambda entry: (entry.is_dir(), entry.name.lower()))


def importable_markdown_files_in_folder(directory: Path) -> list[Path]:
    try:
        directory = directory.expanduser()
        if directory.is_symlink():
            return []
        root = directory.expanduser().resolve()
    except (OSError, RuntimeError):
        return []
    if not root.is_dir():
        return []
    results: list[Path] = []
    for path in root.rglob("*"):
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        if _is_importable_folder_member(path, root):
            results.append(path)
    return sorted(results, key=lambda path: str(path.relative_to(root)).casefold())
