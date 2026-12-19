"""Versioned project key-envelope codec and Argon2id key derivation.

This module owns one trust boundary of the encrypted trust store: how a
random 32-byte project root key (PRK) is wrapped under Argon2id-derived key
encryption keys, how the persisted envelope document is validated and parsed,
and how domain-separated subkeys are derived from the PRK.

It touches no filesystem, environment variable or module-level mutable state.
The one process policy these functions consult, whether a test harness has
opted into the empty passphrase, is passed in by the caller as
``allow_empty_secret``.  :mod:`exegesis_engine.storage.sqlite_store` owns that
switch and keeps the historical underscore names and signatures as thin
wrappers, so its canonical imports and monkeypatch seams are unchanged; the
credential composition (unwrapping both envelopes and checking they agree)
also stays there so a patched ``sqlite_store._unwrap_key_envelope`` still sees
every unwrap.

The envelope wire format (field names, associated-data layout, wrapped
payload bytes, KDF bounds) is defined here and must not change without a
versioned migration.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone
from typing import Any

ENVELOPE_SCHEMA_VERSION = 1
ARGON2ID_VERSION = 19
DEFAULT_ARGON2_TIME_COST = 2
DEFAULT_ARGON2_MEMORY_COST = 65536
DEFAULT_ARGON2_PARALLELISM = 1
DEFAULT_ARGON2_HASH_LEN = 32
SUPPORTED_ENVELOPE_VERSIONS = {1}
SUPPORTED_ENVELOPE_ALGORITHMS = {"AES-256-GCM"}
SUPPORTED_KDF_ALGORITHMS = {"argon2id"}
SUPPORTED_KDF_VERSIONS = {19}
ALLOWED_PAYLOAD_KEYS = {
    "schema_version",
    "project_id",
    "created_at",
    "updated_at",
    "password_envelope",
    "recovery_envelope",
}
ALLOWED_ENVELOPE_KEYS = {
    "envelope_version",
    "algorithm",
    "project_id",
    "purpose",
    "kdf",
    "wrapped_prk",
}
ALLOWED_KDF_KEYS = {
    "algorithm",
    "version",
    "salt",
    "time_cost",
    "memory_cost",
    "parallelism",
    "hash_len",
}
MIN_ARGON2_MEMORY_COST = 1024
MAX_ARGON2_MEMORY_COST = 1048576
MIN_ARGON2_TIME_COST = 1
MAX_ARGON2_TIME_COST = 16
MIN_ARGON2_PARALLELISM = 1
MAX_ARGON2_PARALLELISM = 16
MIN_ARGON2_HASH_LEN = 32
MAX_ARGON2_HASH_LEN = 64
MIN_ARGON2_SALT_LEN = 16
MAX_ARGON2_SALT_LEN = 64


class EnvelopeAuthenticationError(ValueError):
    """Raised when an envelope fails AEAD authentication.

    A wrong password or recovery key is indistinguishable from a tampered
    envelope at the cipher, but both are distinct from a malformed or
    truncated envelope: authentication failures must fail closed without
    touching the database, envelope, backup, marker, or legacy key.
    """


# The class is re-exported by ``sqlite_store``, its canonical import path for
# callers, the client and pickling; keep that as its reported module.
EnvelopeAuthenticationError.__module__ = "exegesis_engine.storage.sqlite_store"


def validate_production_secret(
    secret: str | bytes | None,
    name: str = "secret",
    *,
    allow_empty_secret: bool,
) -> None:
    """Reject empty credentials before Argon2 or encryption execution unless test gate is active."""
    if allow_empty_secret:
        return
    if secret is None:
        raise ValueError(f"{name} must not be None in production mode")
    if isinstance(secret, (bytes, bytearray)):
        if len(secret) == 0:
            raise ValueError(f"Empty {name} is not permitted in production mode")
    elif isinstance(secret, str):
        if len(secret) == 0:
            raise ValueError(f"Empty {name} is not permitted in production mode")
    else:
        if len(str(secret)) == 0:
            raise ValueError(f"Empty {name} is not permitted in production mode")


def derive_argon2id_kek(
    secret: str | bytes,
    salt: bytes,
    *,
    time_cost: int = DEFAULT_ARGON2_TIME_COST,
    memory_cost: int = DEFAULT_ARGON2_MEMORY_COST,
    parallelism: int = DEFAULT_ARGON2_PARALLELISM,
    hash_len: int = DEFAULT_ARGON2_HASH_LEN,
    allow_empty_secret: bool,
) -> bytes:
    validate_production_secret(secret, "KDF secret", allow_empty_secret=allow_empty_secret)
    if not (MIN_ARGON2_TIME_COST <= time_cost <= MAX_ARGON2_TIME_COST):
        raise ValueError(f"KDF time_cost {time_cost} out of bounds ({MIN_ARGON2_TIME_COST}..{MAX_ARGON2_TIME_COST})")
    if not (MIN_ARGON2_MEMORY_COST <= memory_cost <= MAX_ARGON2_MEMORY_COST):
        raise ValueError(f"KDF memory_cost {memory_cost} out of bounds ({MIN_ARGON2_MEMORY_COST}..{MAX_ARGON2_MEMORY_COST})")
    if not (MIN_ARGON2_PARALLELISM <= parallelism <= MAX_ARGON2_PARALLELISM):
        raise ValueError(f"KDF parallelism {parallelism} out of bounds ({MIN_ARGON2_PARALLELISM}..{MAX_ARGON2_PARALLELISM})")
    if not (MIN_ARGON2_HASH_LEN <= hash_len <= MAX_ARGON2_HASH_LEN):
        raise ValueError(f"KDF hash_len {hash_len} out of bounds ({MIN_ARGON2_HASH_LEN}..{MAX_ARGON2_HASH_LEN})")
    if not (MIN_ARGON2_SALT_LEN <= len(salt) <= MAX_ARGON2_SALT_LEN):
        raise ValueError(f"KDF salt length {len(salt)} out of bounds ({MIN_ARGON2_SALT_LEN}..{MAX_ARGON2_SALT_LEN})")
    import argon2.low_level
    if isinstance(secret, str):
        secret_bytes = secret.encode("utf-8")
    else:
        secret_bytes = bytes(secret)
    return argon2.low_level.hash_secret_raw(
        secret=secret_bytes,
        salt=salt,
        time_cost=time_cost,
        memory_cost=memory_cost,
        parallelism=parallelism,
        hash_len=hash_len,
        type=argon2.low_level.Type.ID,
    )


def derive_domain_subkey(prk: bytes, domain: str) -> bytes:
    """Derive a domain-separated 256-bit subkey from the project root key (PRK)."""
    if not isinstance(prk, (bytes, bytearray)) or len(prk) < 32:
        raise ValueError("PRK must be at least 32 bytes")
    info = f"exegesis:{domain}".encode("utf-8")
    return hmac.new(bytes(prk), info, digestmod=hashlib.sha256).digest()


def wrap_key_envelope(
    prk: bytes,
    kek: bytes,
    *,
    project_id: str,
    purpose: str,
    kdf_params: dict[str, Any],
    algorithm: str = "AES-256-GCM",
    envelope_version: int = ENVELOPE_SCHEMA_VERSION,
) -> dict[str, Any]:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if envelope_version not in SUPPORTED_ENVELOPE_VERSIONS:
        raise ValueError(f"unsupported envelope version: {envelope_version}")
    if algorithm not in SUPPORTED_ENVELOPE_ALGORITHMS:
        raise ValueError(f"unsupported envelope cipher algorithm: {algorithm}")
    if not isinstance(prk, (bytes, bytearray)) or len(prk) != 32:
        raise ValueError("PRK must be exactly 32 bytes")
    if not isinstance(kek, (bytes, bytearray)) or len(kek) != 32:
        raise ValueError("KEK must be exactly 32 bytes")

    nonce = secrets.token_bytes(12)
    ad_dict = {
        "algorithm": algorithm,
        "envelope_version": envelope_version,
        "kdf_version": kdf_params.get("version", ARGON2ID_VERSION),
        "project_id": project_id,
        "purpose": purpose,
    }
    ad = json.dumps(ad_dict, sort_keys=True).encode("utf-8")
    aesgcm = AESGCM(kek)
    ciphertext_with_tag = aesgcm.encrypt(nonce, bytes(prk), ad)
    wrapped_bytes = bytes([envelope_version]) + nonce + ciphertext_with_tag
    wrapped_payload = wrapped_bytes.hex()
    return {
        "envelope_version": envelope_version,
        "algorithm": algorithm,
        "project_id": project_id,
        "purpose": purpose,
        "kdf": kdf_params,
        "wrapped_prk": wrapped_payload,
    }


def parse_key_envelope(
    envelope: object,
) -> tuple[int, str, str, str, int, bytes, int, int, int, int, bytes, bytes]:
    """Validate and parse one complete key envelope without running Argon2."""
    if not isinstance(envelope, dict):
        raise ValueError("envelope must be a dictionary")
    extra = set(envelope.keys()) - ALLOWED_ENVELOPE_KEYS
    if extra:
        raise ValueError(f"envelope has unexpected fields: {', '.join(sorted(extra))}")
    required = {"envelope_version", "algorithm", "project_id", "purpose", "kdf", "wrapped_prk"}
    missing = required.difference(envelope)
    if missing:
        raise ValueError(f"envelope missing fields: {', '.join(sorted(missing))}")
    envelope_version = envelope["envelope_version"]
    if type(envelope_version) is not int:
        raise ValueError("invalid envelope version type")
    if envelope_version not in SUPPORTED_ENVELOPE_VERSIONS:
        raise ValueError(f"unsupported envelope version: {envelope_version}")
    algorithm = envelope["algorithm"]
    if algorithm not in SUPPORTED_ENVELOPE_ALGORITHMS:
        raise ValueError(f"unsupported envelope cipher algorithm: {algorithm}")
    project_id = envelope["project_id"]
    purpose = envelope["purpose"]
    if not isinstance(project_id, str) or not project_id or not isinstance(purpose, str) or not purpose:
        raise ValueError("envelope project_id and purpose must be non-empty strings")
    kdf = envelope["kdf"]
    if not isinstance(kdf, dict):
        raise ValueError("envelope missing KDF metadata")
    extra_kdf = set(kdf.keys()) - ALLOWED_KDF_KEYS
    if extra_kdf:
        raise ValueError(f"envelope KDF has unexpected fields: {', '.join(sorted(extra_kdf))}")
    required_kdf = {"algorithm", "version", "salt", "time_cost", "memory_cost", "parallelism", "hash_len"}
    missing_kdf = required_kdf.difference(kdf)
    if missing_kdf:
        raise ValueError(f"envelope KDF missing fields: {', '.join(sorted(missing_kdf))}")
    kdf_alg = kdf["algorithm"]
    if kdf_alg not in SUPPORTED_KDF_ALGORITHMS:
        raise ValueError(f"unsupported KDF algorithm: {kdf_alg}")
    kdf_version = kdf["version"]
    if type(kdf_version) is not int:
        raise ValueError("invalid KDF version type")
    if kdf_version not in SUPPORTED_KDF_VERSIONS:
        raise ValueError(f"unsupported KDF version: {kdf_version}")
    salt_hex = kdf["salt"]
    if not isinstance(salt_hex, str):
        raise ValueError("invalid KDF salt format")
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError as exc:
        raise ValueError("invalid KDF salt hex") from exc
    if len(salt) < MIN_ARGON2_SALT_LEN:
        raise ValueError("KDF salt too short")
    if len(salt) > MAX_ARGON2_SALT_LEN:
        raise ValueError("KDF salt too long")

    time_cost = kdf["time_cost"]
    memory_cost = kdf["memory_cost"]
    parallelism = kdf["parallelism"]
    hash_len = kdf["hash_len"]
    if any(type(value) is not int for value in (time_cost, memory_cost, parallelism, hash_len)):
        raise ValueError("invalid KDF parameter type")

    if (
        time_cost < MIN_ARGON2_TIME_COST
        or memory_cost < MIN_ARGON2_MEMORY_COST
        or parallelism < MIN_ARGON2_PARALLELISM
        or hash_len < MIN_ARGON2_HASH_LEN
    ):
        raise ValueError("KDF parameters below minimum security floor")

    if (
        time_cost > MAX_ARGON2_TIME_COST
        or memory_cost > MAX_ARGON2_MEMORY_COST
        or parallelism > MAX_ARGON2_PARALLELISM
        or hash_len > MAX_ARGON2_HASH_LEN
    ):
        raise ValueError("KDF parameters exceed maximum allowed resource limit")
    if hash_len != 32:
        raise ValueError("KDF hash_len must match AES-256")
    wrapped_hex = envelope["wrapped_prk"]
    if not isinstance(wrapped_hex, str):
        raise ValueError("envelope missing wrapped_prk")
    try:
        wrapped_bytes = bytes.fromhex(wrapped_hex)
    except ValueError as exc:
        raise ValueError("invalid wrapped_prk hex") from exc

    if len(wrapped_bytes) != 1 + 12 + 32 + 16:
        raise ValueError("invalid wrapped envelope payload length")
    version = wrapped_bytes[0]
    if version != envelope_version:
        raise ValueError("wrapped payload version mismatch")
    nonce = wrapped_bytes[1:13]
    ciphertext_with_tag = wrapped_bytes[13:]
    return (
        envelope_version, algorithm, project_id, purpose, kdf_version, salt,
        time_cost, memory_cost, parallelism, hash_len, nonce, ciphertext_with_tag,
    )


def unwrap_key_envelope(
    envelope: dict[str, Any],
    secret: str | bytes,
    *,
    allow_empty_secret: bool,
) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not allow_empty_secret:
        if secret is None or (isinstance(secret, (bytes, bytearray, str)) and len(secret) == 0):
            raise EnvelopeAuthenticationError("Empty envelope secret is not permitted in production mode")
    (
        envelope_version, algorithm, project_id, purpose, kdf_version, salt,
        time_cost, memory_cost, parallelism, hash_len, nonce, ciphertext_with_tag,
    ) = parse_key_envelope(envelope)
    kek = derive_argon2id_kek(
        secret,
        salt,
        time_cost=time_cost,
        memory_cost=memory_cost,
        parallelism=parallelism,
        hash_len=hash_len,
        allow_empty_secret=allow_empty_secret,
    )
    ad_dict = {
        "algorithm": algorithm,
        "envelope_version": envelope_version,
        "kdf_version": kdf_version,
        "project_id": project_id,
        "purpose": purpose,
    }
    ad = json.dumps(ad_dict, sort_keys=True).encode("utf-8")
    try:
        aesgcm = AESGCM(kek)
        prk = aesgcm.decrypt(nonce, ciphertext_with_tag, ad)
    except Exception as exc:
        raise EnvelopeAuthenticationError(
            "envelope integrity check failed (authentication error or incorrect secret)"
        ) from exc
    if len(prk) != 32:
        raise ValueError("unwrapped PRK must be exactly 32 bytes")
    return prk


def validate_envelopes_payload_schema(envelopes: object) -> None:
    """Validate the complete envelope document schema without running Argon2.

    This is the structural half of ``sqlite_store._validate_envelopes_payload``;
    authenticating supplied credentials against the two envelopes stays with
    the caller.
    """
    if not isinstance(envelopes, dict):
        raise ValueError("envelope payload must be a dictionary")
    extra = set(envelopes.keys()) - ALLOWED_PAYLOAD_KEYS
    if extra:
        raise ValueError(f"envelope payload has unexpected fields: {', '.join(sorted(extra))}")
    required = {"schema_version", "project_id", "created_at", "password_envelope", "recovery_envelope"}
    missing = required.difference(envelopes)
    if missing:
        raise ValueError(f"envelope payload missing fields: {', '.join(sorted(missing))}")
    if type(envelopes["schema_version"]) is not int or envelopes["schema_version"] not in SUPPORTED_ENVELOPE_VERSIONS:
        raise ValueError("unsupported envelope payload schema version")
    project_id = envelopes["project_id"]
    if not isinstance(project_id, str) or not project_id:
        raise ValueError("envelope payload project_id must be a non-empty string")
    created_at = envelopes["created_at"]
    if not isinstance(created_at, str) or not created_at:
        raise ValueError("envelope payload created_at must be a non-empty string")
    try:
        parsed_created_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("envelope payload created_at must be an ISO-8601 timestamp") from exc
    if parsed_created_at.tzinfo is None:
        raise ValueError("envelope payload created_at must include a timezone")

    if "updated_at" in envelopes and envelopes["updated_at"] is not None:
        updated_at = envelopes["updated_at"]
        if not isinstance(updated_at, str) or not updated_at:
            raise ValueError("envelope payload updated_at must be a non-empty string")
        try:
            parsed_updated_at = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("envelope payload updated_at must be an ISO-8601 timestamp") from exc
        if parsed_updated_at.tzinfo is None:
            raise ValueError("envelope payload updated_at must include a timezone")

    for field_name, expected_purpose in (
        ("password_envelope", "password_kek_v1"),
        ("recovery_envelope", "recovery_kek_v1"),
    ):
        parsed_envelope = parse_key_envelope(envelopes[field_name])
        if parsed_envelope[2] != project_id:
            raise ValueError(f"{field_name} project_id does not match payload")
        if parsed_envelope[3] != expected_purpose:
            raise ValueError(f"{field_name} has an invalid purpose")


def build_envelopes_payload(
    prk: bytes,
    project_id: str,
    password: str | bytes,
    recovery_secret: str | bytes | None = None,
    *,
    time_cost: int = DEFAULT_ARGON2_TIME_COST,
    memory_cost: int = DEFAULT_ARGON2_MEMORY_COST,
    allow_empty_secret: bool,
) -> tuple[dict[str, Any], str]:
    if not (MIN_ARGON2_TIME_COST <= time_cost <= MAX_ARGON2_TIME_COST):
        raise ValueError(f"time_cost {time_cost} out of bounds ({MIN_ARGON2_TIME_COST}..{MAX_ARGON2_TIME_COST})")
    if not (MIN_ARGON2_MEMORY_COST <= memory_cost <= MAX_ARGON2_MEMORY_COST):
        raise ValueError(f"memory_cost {memory_cost} out of bounds ({MIN_ARGON2_MEMORY_COST}..{MAX_ARGON2_MEMORY_COST})")

    validate_production_secret(password, "password", allow_empty_secret=allow_empty_secret)

    if recovery_secret is None:
        if not allow_empty_secret:
            raise ValueError(
                "A durable recovery secret must be supplied when building envelopes in production mode"
            )
        recovery_key_str = secrets.token_hex(32)
    elif isinstance(recovery_secret, bytes):
        if not allow_empty_secret and len(recovery_secret) == 0:
            raise ValueError("Empty recovery secret is not permitted in production mode")
        recovery_key_str = recovery_secret.hex()
    else:
        recovery_key_str = str(recovery_secret)
        if not allow_empty_secret and len(recovery_key_str) == 0:
            raise ValueError("Empty recovery secret is not permitted in production mode")

    pwd_salt = secrets.token_bytes(16)
    pwd_kdf_params = {
        "algorithm": "argon2id",
        "version": ARGON2ID_VERSION,
        "salt": pwd_salt.hex(),
        "time_cost": time_cost,
        "memory_cost": memory_cost,
        "parallelism": DEFAULT_ARGON2_PARALLELISM,
        "hash_len": DEFAULT_ARGON2_HASH_LEN,
    }
    pwd_kek = derive_argon2id_kek(
        password, pwd_salt, time_cost=time_cost, memory_cost=memory_cost,
        allow_empty_secret=allow_empty_secret,
    )
    pwd_envelope = wrap_key_envelope(
        prk,
        pwd_kek,
        project_id=project_id,
        purpose="password_kek_v1",
        kdf_params=pwd_kdf_params,
    )

    rec_salt = secrets.token_bytes(16)
    rec_kdf_params = {
        "algorithm": "argon2id",
        "version": ARGON2ID_VERSION,
        "salt": rec_salt.hex(),
        "time_cost": time_cost,
        "memory_cost": memory_cost,
        "parallelism": DEFAULT_ARGON2_PARALLELISM,
        "hash_len": DEFAULT_ARGON2_HASH_LEN,
    }
    rec_kek = derive_argon2id_kek(
        recovery_key_str, rec_salt, time_cost=time_cost, memory_cost=memory_cost,
        allow_empty_secret=allow_empty_secret,
    )
    rec_envelope = wrap_key_envelope(
        prk,
        rec_kek,
        project_id=project_id,
        purpose="recovery_kek_v1",
        kdf_params=rec_kdf_params,
    )

    payload = {
        "schema_version": ENVELOPE_SCHEMA_VERSION,
        "project_id": project_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "password_envelope": pwd_envelope,
        "recovery_envelope": rec_envelope,
    }
    return payload, recovery_key_str
