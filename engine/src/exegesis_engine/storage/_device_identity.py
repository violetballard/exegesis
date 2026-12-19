"""Installation-scoped device identity service.

This module owns one boundary of the encrypted trust store: the per-installation
author principal and Ed25519 signing identity.  It owns

- the process caches of loaded identities and the lock that guards them,
- where the identity record lives by default (environment overrides, the
  hermetic-test location and the per-platform application-support path),
- the naming of the identity master-key sidecar, and
- the load / legacy-migrate / create algorithm for the encrypted identity
  record (``schema_version`` 3, ``exegesis_encrypted_device_identity``).

It does not own the filesystem, lock, crypto or error primitives that
algorithm uses.  :mod:`exegesis_engine.storage.sqlite_store` passes them in as
an :class:`IdentityIO` built at each call, so its symlink refusal, protected
read policy, cross-process device lock, atomic publication (with its fsync
seams), encrypt/decrypt and fingerprint formula stay single-sourced there, a
patch of any of those names on that module still reaches identity reads and
writes, and ``TrustStoreOpenError`` keeps its canonical module.  The historical
underscore names remain importable from ``sqlite_store``.

The encrypted record binds the key pair's fingerprint to its ciphertext.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
import threading
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Callable, NamedTuple

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

DEVICE_IDENTITY_LOCK = threading.RLock()
DEVICE_IDENTITY_CACHE: dict[str, tuple[str, str]] = {}
DEVICE_IDENTITY_KEY_CACHE: dict[str, ed25519.Ed25519PrivateKey] = {}
DEVICE_IDENTITY_ENV = "EXEGESIS_DEVICE_IDENTITY_PATH"
_LEGACY_IDENTITY_SCHEMA_VERSION = 2
_IDENTITY_SCHEMA_VERSION = 3
_IDENTITY_FORMAT = "exegesis_encrypted_device_identity"
_LEGACY_CIPHERTEXT_VERSION = b"\x01"
_LEGACY_NONCE_BYTES = 16
_LEGACY_MAC_BYTES = 32


class IdentityIO(NamedTuple):
    """Primitives the identity algorithm borrows from the store module.

    Each field is the store module's current binding of the named helper at
    the time the caller builds this tuple.
    """

    verify_not_symlink: Callable[[Path], None]
    device_key_lock: Callable[[Path], AbstractContextManager[None]]
    read_identity_json: Callable[[Path], str]
    load_or_create_master_key: Callable[[Path], bytes]
    atomic_write_bytes: Callable[[Path, bytes], None]
    encrypt_identity: Callable[[bytes, bytes, str], bytes]
    decrypt_identity: Callable[[bytes, bytes, str], bytes]
    public_key_fingerprint: Callable[[bytes], str]
    open_error: type[Exception]


def is_hermetic_test_mode() -> bool:
    hermetic = os.environ.get("EXEGESIS_HERMETIC_TESTS")
    if hermetic is not None and hermetic.strip().lower() in ("1", "true", "yes", "on"):
        return True
    runner_active = os.environ.get("EXEGESIS_TEST_RUNNER_ACTIVE")
    if runner_active is not None and runner_active.strip().lower() in ("1", "true", "yes", "on"):
        return True
    return False


def default_device_identity_path() -> Path:
    override = os.environ.get(DEVICE_IDENTITY_ENV)
    if override is not None and override.strip():
        return Path(override.strip())
    # Retain this old location hint for signing-identity continuity only.
    # The device wrapping-secret file is never read or used for project access.
    key_override = os.environ.get("EXEGESIS_DEVICE_KEY_PATH")
    if key_override is not None and key_override.strip():
        return Path(key_override.strip()).parent / ".exegesis_device_identity.json"
    app_support = os.environ.get("EXEGESIS_APP_SUPPORT_DIR")
    if app_support is not None and app_support.strip():
        return Path(app_support.strip()) / "device_identity.json"
    if is_hermetic_test_mode():
        return Path(tempfile.gettempdir()) / f"exegesis-hermetic-device-identity-{os.getpid()}" / "device_identity.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Exegesis" / "device_identity.json"
    if sys.platform.startswith("win"):
        return Path.home() / "AppData" / "Local" / "Exegesis" / "device_identity.json"
    return Path.home() / ".config" / "exegesis" / "device_identity.json"


def device_identity_key_path(target_path: Path) -> Path:
    return target_path.parent / f".{target_path.stem}_key.bin"


def clear_device_identity_cache() -> None:
    with DEVICE_IDENTITY_LOCK:
        DEVICE_IDENTITY_CACHE.clear()
        DEVICE_IDENTITY_KEY_CACHE.clear()


def _decrypt_legacy_identity(payload: bytes, key: bytes) -> bytes:
    """Read the authenticated ciphertext written by schema-2 installations."""
    body_offset = 1 + _LEGACY_NONCE_BYTES
    if len(payload) < body_offset + _LEGACY_MAC_BYTES:
        raise ValueError("invalid encrypted payload")
    if payload[:1] != _LEGACY_CIPHERTEXT_VERSION:
        raise ValueError("unsupported encrypted payload version")

    body, recorded_mac = payload[:-_LEGACY_MAC_BYTES], payload[-_LEGACY_MAC_BYTES:]
    expected_mac = hmac.digest(key, body, "sha256")
    if not hmac.compare_digest(recorded_mac, expected_mac):
        raise ValueError("encrypted payload integrity check failed")

    nonce = body[1:body_offset]
    ciphertext = body[body_offset:]
    plaintext = bytearray()
    block_size = hashlib.sha256().digest_size
    for counter, offset in enumerate(range(0, len(ciphertext), block_size)):
        mask = hashlib.sha256(key + nonce + counter.to_bytes(8, "big")).digest()
        block = ciphertext[offset : offset + block_size]
        plaintext.extend(byte ^ pad for byte, pad in zip(block, mask))
    return bytes(plaintext)


def _write_identity_record(
    target_path: Path,
    author_principal_id: str,
    signing_key: ed25519.Ed25519PrivateKey,
    io: IdentityIO,
) -> str:
    private_key = signing_key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_key = signing_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    fingerprint = io.public_key_fingerprint(public_key)
    identity_master_key = io.load_or_create_master_key(device_identity_key_path(target_path))
    inner_payload = {"author_principal_id": author_principal_id, "device_signing_key": private_key.hex()}
    encrypted_identity = io.encrypt_identity(
        json.dumps(inner_payload, sort_keys=True).encode("utf-8"), identity_master_key, fingerprint
    )
    outer_payload = {
        "schema_version": _IDENTITY_SCHEMA_VERSION,
        "format": _IDENTITY_FORMAT,
        "public_key_fingerprint": fingerprint,
        "device_public_key": public_key.hex(),
        "encrypted_identity": encrypted_identity.hex(),
    }
    io.atomic_write_bytes(target_path, json.dumps(outer_payload, indent=2).encode("utf-8"))
    return fingerprint


def get_or_create_device_identity(
    identity_path: Path | str | None,
    io: IdentityIO,
) -> tuple[str, str, ed25519.Ed25519PrivateKey]:
    """Load or generate the installation-scoped opaque principal and Ed25519 signing identity."""
    if identity_path is None:
        target_path = default_device_identity_path()
    else:
        target_path = Path(identity_path)

    io.verify_not_symlink(target_path)
    io.verify_not_symlink(target_path.parent)

    cache_key = str(target_path)
    # Protect both caches and the on-disk pair; losing first-creators re-check
    # the winning key and identity only after acquiring the process-safe lock.
    with DEVICE_IDENTITY_LOCK, io.device_key_lock(target_path):
        if cache_key in DEVICE_IDENTITY_CACHE and cache_key in DEVICE_IDENTITY_KEY_CACHE:
            prin_id, fp = DEVICE_IDENTITY_CACHE[cache_key]
            return prin_id, fp, DEVICE_IDENTITY_KEY_CACHE[cache_key]

        if target_path.exists() or target_path.is_symlink() or os.path.islink(target_path):
            try:
                raw_text = io.read_identity_json(target_path)
                data = json.loads(raw_text)
                if not isinstance(data, dict):
                    raise ValueError("Device identity file must be a JSON dictionary")

                encrypted = "encrypted_identity" in data
                if encrypted:
                    schema_version = data.get("schema_version")
                    if schema_version not in (_LEGACY_IDENTITY_SCHEMA_VERSION, _IDENTITY_SCHEMA_VERSION) or data.get("format") != _IDENTITY_FORMAT:
                        raise ValueError("Unsupported encrypted device identity format")
                    encrypted_hex = data.get("encrypted_identity")
                    expected_fingerprint = data.get("public_key_fingerprint")
                    if not isinstance(encrypted_hex, str) or not encrypted_hex.strip():
                        raise ValueError("Device identity missing encrypted_identity payload")
                    if not isinstance(expected_fingerprint, str) or not expected_fingerprint:
                        raise ValueError("Device identity missing public key fingerprint")

                    key_path = device_identity_key_path(target_path)
                    io.verify_not_symlink(key_path)
                    if not key_path.exists() and not key_path.is_symlink() and not os.path.islink(key_path):
                        raise ValueError(f"Device identity encryption key file missing at {key_path}")

                    identity_master_key = io.load_or_create_master_key(key_path)
                    ciphertext = bytes.fromhex(encrypted_hex.strip())
                    if schema_version == _LEGACY_IDENTITY_SCHEMA_VERSION:
                        # Keep the legacy record readable by existing installations.
                        decrypted_bytes = _decrypt_legacy_identity(ciphertext, identity_master_key)
                    else:
                        decrypted_bytes = io.decrypt_identity(ciphertext, identity_master_key, expected_fingerprint)
                    inner_data = json.loads(decrypted_bytes.decode("utf-8"))
                    if not isinstance(inner_data, dict):
                        raise ValueError("Decrypted identity is not a dictionary")

                    author_principal_id = inner_data.get("author_principal_id")
                    priv_hex = inner_data.get("device_signing_key")
                elif "author_principal_id" in data and "device_signing_key" in data:
                    author_principal_id = data.get("author_principal_id")
                    priv_hex = data.get("device_signing_key")
                else:
                    raise ValueError("Device identity file is missing required fields")
                if (
                    not isinstance(author_principal_id, str)
                    or not author_principal_id.strip()
                    or not isinstance(priv_hex, str)
                    or not priv_hex.strip()
                ):
                    raise ValueError(
                        "Decrypted identity missing valid author_principal_id or device_signing_key"
                    )

                priv_bytes = bytes.fromhex(priv_hex.strip())
                signing_key = ed25519.Ed25519PrivateKey.from_private_bytes(priv_bytes)
                pub_bytes = signing_key.public_key().public_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PublicFormat.Raw,
                )
                fp = io.public_key_fingerprint(pub_bytes)
                if encrypted:
                    if data.get("public_key_fingerprint") != fp or data.get("device_public_key") != pub_bytes.hex():
                        raise ValueError("Device identity public key does not match the encrypted signing key")
                else:
                    _write_identity_record(target_path, author_principal_id.strip(), signing_key, io)
                DEVICE_IDENTITY_CACHE[cache_key] = (author_principal_id.strip(), fp)
                DEVICE_IDENTITY_KEY_CACHE[cache_key] = signing_key
                return author_principal_id.strip(), fp, signing_key
            except Exception as exc:
                if isinstance(exc, io.open_error):
                    raise
                raise RuntimeError(
                    f"Failed to load or decrypt device identity at {target_path}: {exc}"
                ) from exc

        author_principal_id = f"principal_{secrets.token_hex(16)}"
        signing_key = ed25519.Ed25519PrivateKey.generate()
        fp = _write_identity_record(target_path, author_principal_id, signing_key, io)

        DEVICE_IDENTITY_CACHE[cache_key] = (author_principal_id, fp)
        DEVICE_IDENTITY_KEY_CACHE[cache_key] = signing_key
        return author_principal_id, fp, signing_key
