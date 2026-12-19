"""Identity fingerprints and lifecycle signatures for A2UI surface candidates.

Canonical reference digests, the error-safe fingerprint used in exception
text, and the HMAC signature that marks a lifecycle capture.
Standard library only, so importing a fingerprint does not load the
lifecycle or the AppAction executor.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any


def _is_sha256_digest(value: object, *, accept_uppercase: bool = False) -> bool:
    """Return whether value is a 64-character hex SHA-256 digest.

    The canonical form is lowercase. ``accept_uppercase`` admits stored
    digests whose callers lowercase them before use.
    """
    alphabet = "0123456789abcdefABCDEF" if accept_uppercase else "0123456789abcdef"
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in alphabet for character in value)
    )


def _canonical_json(value: object, *, ensure_ascii: bool) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=ensure_ascii, default=str)


def _json_sha256(value: object, *, ensure_ascii: bool) -> str:
    canonical = _canonical_json(value, ensure_ascii=ensure_ascii)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_numeric_for_fingerprint(val: object) -> object:
    if isinstance(val, bool):
        return val
    if isinstance(val, float) and val.is_integer():
        return int(val)
    if isinstance(val, dict):
        return {k: _normalize_numeric_for_fingerprint(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_normalize_numeric_for_fingerprint(item) for item in val]
    if isinstance(val, set):
        return sorted([_normalize_numeric_for_fingerprint(item) for item in val], key=lambda x: str(x))
    return val


# What canonical JSON encoding raises for malformed values: lone surrogates
# (UnicodeEncodeError), mixed-type mapping keys (TypeError), very deep nesting
# (RecursionError) and integers beyond the conversion limit (ValueError).
_UNFINGERPRINTABLE_ERRORS = (TypeError, ValueError, RecursionError)


def _error_reference_fingerprint(value: object) -> str:
    """Fingerprint a caller-supplied value for error text without raising.

    An error path must report the original problem; a value that cannot be
    canonically fingerprinted is named by a fixed marker instead.
    """
    try:
        return identity_reference_fingerprint(value)
    except _UNFINGERPRINTABLE_ERRORS:
        return "unavailable"


def identity_reference_fingerprint(value: object) -> str:
    """Return the canonical digest used for redacted A2UI identity references."""
    return _json_sha256(_normalize_numeric_for_fingerprint(value), ensure_ascii=False)


def _provenance_fingerprint(provenance: object) -> str:
    """Return a deterministic audit-safe fingerprint for encrypted provenance."""
    return _json_sha256(provenance, ensure_ascii=True)


def _compute_lifecycle_integrity_sig(candidate_id: str, prov: dict[str, Any], key: bytes) -> str:
    prov_without_sig = {k: v for k, v in prov.items() if k != "_lifecycle_integrity_sig"}
    payload = {
        "sig_version": 2,
        "candidate_id": str(candidate_id),
        "provenance": prov_without_sig,
    }
    data = _canonical_json(payload, ensure_ascii=True)
    return hmac.new(key, data.encode("utf-8"), hashlib.sha256).hexdigest()


def _is_verified_lifecycle_capture(candidate_id: str, prov: dict[str, Any], key: bytes | None = None) -> bool:
    if not isinstance(prov, dict) or not isinstance(key, (bytes, bytearray)) or not key:
        return False
    sig = prov.get("_lifecycle_integrity_sig")
    if not isinstance(sig, str) or not sig.strip():
        return False
    sig_clean = sig.strip().lower()
    if not _is_sha256_digest(sig_clean):
        # compare_digest raises TypeError for non-ASCII text; a value that is
        # not a hex digest can never be a valid signature.
        return False
    try:
        expected_v2 = _compute_lifecycle_integrity_sig(candidate_id, prov, bytes(key))
    except _UNFINGERPRINTABLE_ERRORS:
        return False
    return hmac.compare_digest(sig_clean, expected_v2.lower())


__all__ = [
    "identity_reference_fingerprint",
]
