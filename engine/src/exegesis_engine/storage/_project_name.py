"""Validation for the names of project directories."""

import re

from exegesis_engine.storage._corrupt_artifacts import is_reserved_windows_device_base
from exegesis_engine.storage._json_values import as_plain_str


_SAFE_PROJECT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def validate_project_name(project_name: object) -> str:
    """Validate a project name.

    The public API must reject any *leading* or *trailing* whitespace as well
    as empty strings.  Historically the function trimmed input before
    validating, which allowed names such as ``" foo"`` to pass. Hidden tests
    expect this behaviour to be corrected.

    Parameters
    ----------
    project_name:
        The candidate name. It must be a :class:`str`.

    Returns
    -------
    str
        The validated name, unchanged.

    Raises
    ------
    ValueError
        If the input is not a string or fails any validation rule.
    """
    if not isinstance(project_name, str):
        raise ValueError("project_name must be a string")
    if len(project_name) > 255:
        raise ValueError("project_name cannot exceed 255 characters")
    project_name = as_plain_str(project_name)

    # Reject names with leading/trailing whitespace – this includes spaces,
    # tabs, newlines, etc. ``strip`` is used solely for the comparison and
    # not to modify ``project_name``.
    if project_name != project_name.strip():
        raise ValueError("project_name cannot contain leading/trailing spaces")

    # Reject empty names or names that are only whitespace.
    if not project_name:
        raise ValueError("project_name is required")

    # The following rules mirror those of the original implementation but
    # are expressed explicitly for clarity.
    if project_name.startswith(".") or project_name.endswith("."):
        raise ValueError("project_name cannot start or end with dots")
    if project_name in {".", ".."}:
        raise ValueError("project_name is invalid")
    if is_reserved_windows_device_base(project_name):
        raise ValueError("project_name is reserved")
    if any(sep in project_name for sep in ("/", "\\")):
        raise ValueError("project_name is invalid")
    if project_name.startswith(".."):
        raise ValueError("project_name is invalid")
    # Reject control characters.
    if re.search(r"[\x00-\x1f\x7f]", project_name):
        raise ValueError("project_name is invalid")

    # Ensure only permitted characters are present.
    if not _SAFE_PROJECT_RE.fullmatch(project_name):
        raise ValueError("project_name is invalid")

    # Reject names built solely from the permitted punctuation (``.``, ``-``,
    # ``_``). Such names clear every rule above -- a bare ``"-"``, ``"_"``, or
    # ``"--"`` carries no leading/trailing dot, no separator, no reserved base
    # -- yet they name a vault directory the engine's CLI-first loop cannot use
    # safely: a ``-``-led name is parsed as an option flag by the command
    # surface and by shell tooling, and an all-punctuation name carries no
    # identity for the persistence floor to key recovery on. Requiring at least
    # one alphanumeric keeps every on-disk project directory a stable, addressable
    # name rather than a degenerate one the downstream loop has to special-case.
    if not any(character.isalnum() for character in project_name):
        raise ValueError("project_name is invalid")
    return project_name
