"""Credential shape patterns with the thresholds used by each redaction boundary."""

from __future__ import annotations

import re


def _compile_secret_value_pattern(
    *, sk_minimum: int, github_minimum: int, include_password_and_credential: bool
) -> re.Pattern[str]:
    assignments = r"api[_-]?key|token|secret"
    if include_password_and_credential:
        assignments += "|password|credential"
    return re.compile(
        r"(?:bearer\s+[A-Za-z0-9._~+/=-]+|"
        rf"sk-[A-Za-z0-9_-]{{{sk_minimum},}}|gh[posur]_[A-Za-z0-9_]{{{github_minimum},255}}|"
        r"xox[bpar]-[A-Za-z0-9-]{10,}|AIzaSy[A-Za-z0-9_-]{33}|"
        rf"(?:{assignments})\s*[:=]\s*\S+)",
        re.IGNORECASE,
    )


# The audit store withholds shorter tokens. Action payloads use longer minima,
# and support diagnostics use those same minima with fewer assignment labels.
AUDIT_SECRET_VALUE_RE = _compile_secret_value_pattern(
    sk_minimum=5, github_minimum=20, include_password_and_credential=True
)
ACTION_SECRET_VALUE_RE = _compile_secret_value_pattern(
    sk_minimum=12, github_minimum=36, include_password_and_credential=True
)
SUPPORT_SECRET_VALUE_RE = _compile_secret_value_pattern(
    sk_minimum=12, github_minimum=36, include_password_and_credential=False
)

# Action payloads and support diagnostics also check this case-sensitive shape.
AWS_KEY_RE = re.compile(r"(?:A3T[A-Z0-9]|AKIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA|ASIA)[A-Z0-9]{16}")
