from __future__ import annotations

import json
import secrets
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDFExpand

_ARTIFACT_VERSION = b"\x02"
_ARTIFACT_NONCE_BYTES = 12
_GCM_TAG_BYTES = 16
_KEY_BYTES = 32


def _require_key(key: object) -> None:
    if not isinstance(key, (bytes, bytearray)):
        raise TypeError("encryption key must be bytes")
    if len(key) != _KEY_BYTES:
        raise ValueError(f"encryption key must be exactly {_KEY_BYTES} bytes")


def _artifact_cipher(key: bytes, domain: str, owner: str) -> tuple[AESGCM, bytes]:
    _require_key(key)
    if not domain or not owner:
        raise ValueError("encrypted artifact requires a domain and owner")
    purpose = f"at-rest-artifact/v2/{domain}"
    associated_data = _ARTIFACT_VERSION + json.dumps(
        [purpose, owner], separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")
    artifact_key = HKDFExpand(
        algorithm=hashes.SHA256(), length=_KEY_BYTES, info=purpose.encode("utf-8"),
    ).derive(bytes(key))
    return AESGCM(artifact_key), associated_data


def encrypt_artifact(plaintext: bytes, key: bytes, *, domain: str, owner: str) -> bytes:
    """Seal one artifact under its format, domain and stable owner."""
    cipher, associated_data = _artifact_cipher(key, domain, owner)
    nonce = secrets.token_bytes(_ARTIFACT_NONCE_BYTES)
    return _ARTIFACT_VERSION + nonce + cipher.encrypt(nonce, plaintext, associated_data)


def decrypt_artifact(payload: bytes, key: bytes, *, domain: str, owner: str) -> bytes:
    """Read a version-2 artifact and authenticate its expected scope."""
    body_offset = 1 + _ARTIFACT_NONCE_BYTES
    if not payload or payload[:1] != _ARTIFACT_VERSION:
        raise ValueError("unsupported encrypted payload version")
    if len(payload) < body_offset + _GCM_TAG_BYTES:
        raise ValueError("invalid encrypted payload")
    cipher, associated_data = _artifact_cipher(key, domain, owner)
    try:
        return cipher.decrypt(payload[1:body_offset], payload[body_offset:], associated_data)
    except InvalidTag as exc:
        raise ValueError("encrypted payload integrity check failed") from exc


@dataclass(frozen=True)
class ProjectImageKey:
    """The database key scoped to the project authenticated by its envelope."""

    key: bytes = field(repr=False)
    project_id: str

    def seal(self, plaintext: bytes) -> bytes:
        return encrypt_artifact(plaintext, self.key, domain="project-image", owner=self.project_id)

    def open(self, ciphertext: bytes) -> bytes:
        return decrypt_artifact(ciphertext, self.key, domain="project-image", owner=self.project_id)
