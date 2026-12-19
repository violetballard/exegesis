"""Field checks shared by the command inputs and results.

Each check raises the exception and sentence the command dataclasses have
always raised for one wrong field, so an input or result states which rule
applies to a field instead of spelling the rule out again.
"""

from __future__ import annotations


def require_bool(value: object, name: str) -> None:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a boolean")


def require_text(value: object, name: str, *, allow_blank: bool = False) -> None:
    """A string that is not empty or whitespace only unless ``allow_blank``."""
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if not allow_blank and not value.strip():
        raise ValueError(f"{name} cannot be empty or whitespace only")


def optional_text(value: object, name: str, *, allow_blank: bool = False) -> None:
    """None, or a string that is not empty or whitespace only unless ``allow_blank``."""
    if value is None:
        return
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string or None")
    if not allow_blank and not value.strip():
        raise ValueError(f"{name} cannot be empty or whitespace only")


def check_blocker(blocker_step: object, blocker_reason: object) -> None:
    """Every result names the step it reports on, and a reason that may be empty."""
    if not isinstance(blocker_step, str):
        raise TypeError("blocker_step must be a string")
    if not isinstance(blocker_reason, str):
        raise TypeError("blocker_reason must be a string")
    if not blocker_step.strip():
        raise ValueError("blocker_step cannot be empty or whitespace only")


def optional_hex_digest(value: object, name: str) -> None:
    """None, or a SHA-256 digest written as 64 hexadecimal characters."""
    if value is None:
        return
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string or None")
    if len(value) != 64:
        raise ValueError(f"{name} must be a 64-character hex digest")
    try:
        int(value, 16)
    except ValueError as exc:
        raise ValueError(f"{name} must be a hex digest") from exc


def check_artifact_digest(artifact_size_bytes: object, artifact_sha256: object) -> None:
    """A written artifact's byte count and digest, both present or both absent."""
    if artifact_size_bytes is not None:
        if not isinstance(artifact_size_bytes, int) or isinstance(artifact_size_bytes, bool):
            raise TypeError("artifact_size_bytes must be an integer or None")
        if artifact_size_bytes < 0:
            raise ValueError("artifact_size_bytes cannot be negative")
    optional_hex_digest(artifact_sha256, "artifact_sha256")
    # Export verification is an atomic claim: an unpaired byte count or
    # digest could be mistaken for a complete redacted-artifact receipt by
    # a caller that forwards this normalized command result.
    if (artifact_size_bytes is None) != (artifact_sha256 is None):
        raise ValueError(
            "artifact_size_bytes and artifact_sha256 must be provided together"
        )
