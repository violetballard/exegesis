"""Canonical confidentiality profiles and fail-closed enforcement."""

from __future__ import annotations

from typing import Final, Literal, cast, get_args

ConfidentialityProfile = Literal["confidential", "standard"]

CONFIDENTIAL_PROFILE: Final = "confidential"
STANDARD_PROFILE: Final = "standard"
CONFIDENTIALITY_PROFILES: Final[frozenset[str]] = frozenset(get_args(ConfidentialityProfile))

_PROFILE_LIST = ", ".join(sorted(CONFIDENTIALITY_PROFILES))


def is_confidentiality_profile(value: object) -> bool:
    """Whether the value is already a canonical profile."""
    return type(value) is str and value in CONFIDENTIALITY_PROFILES


def parse_confidentiality_profile(
    value: object,
    *,
    field_name: str = "confidentiality_profile",
) -> ConfidentialityProfile:
    """Normalize a known input profile and reject unknown values."""
    profile = value.strip().lower() if type(value) is str else None
    if not is_confidentiality_profile(profile):
        raise ValueError(f"{field_name} must be one of: {_PROFILE_LIST}")
    return cast(ConfidentialityProfile, profile)


def enforces_confidentiality(profile: object) -> bool:
    """Require confidential rules unless the profile is canonical standard."""
    return type(profile) is not str or profile != STANDARD_PROFILE
