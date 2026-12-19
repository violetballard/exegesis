from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
from threading import Lock
from typing import Protocol

KEYRING_SERVICE = "exegesis.developer.providers"
MISTRAL_ACCOUNT = "mistral"
CLAUDE_ACCOUNT = "claude"
GOOGLE_ACCOUNT = "google"
OPENAI_ACCOUNT = "openai"
LOCAL_OPENAI_ACCOUNT = "local_openai"
PROVIDER_CREDENTIAL_ACCOUNTS = {
    MISTRAL_ACCOUNT: MISTRAL_ACCOUNT,
    CLAUDE_ACCOUNT: CLAUDE_ACCOUNT,
    GOOGLE_ACCOUNT: GOOGLE_ACCOUNT,
    OPENAI_ACCOUNT: OPENAI_ACCOUNT,
    LOCAL_OPENAI_ACCOUNT: LOCAL_OPENAI_ACCOUNT,
}
PROVIDER_BUNDLE_ACCOUNT = "provider-api-keys-v1"
_PROVIDER_STORE_LOCK = Lock()


class CredentialStoreError(RuntimeError):
    """Raised when secure credential storage cannot be used safely."""


@dataclass(frozen=True)
class CredentialStoreStatus:
    available: bool
    backend_name: str = ""
    error_message: str = ""


class CredentialStore(Protocol):
    def get_secret(self, account: str) -> str: ...

    def set_secret(self, account: str, secret: str) -> None: ...

    def delete_secret(self, account: str) -> None: ...

    def status(self) -> CredentialStoreStatus: ...


class KeyringCredentialStore:
    def __init__(self, service: str = KEYRING_SERVICE) -> None:
        from exegesis_textual.services.projects import first_run_test_profile
        profile = first_run_test_profile()
        if profile:
            service += ".ui-test." + profile[0].name
        self._service = service

    def get_secret(self, account: str) -> str:
        try:
            secret = self._keyring().get_password(self._service, account)
        except Exception as exc:
            raise CredentialStoreError("Secure credential storage is unavailable or locked.") from exc
        return secret or ""

    def set_secret(self, account: str, secret: str) -> None:
        try:
            self._keyring().set_password(self._service, account, secret)
        except Exception as exc:
            raise CredentialStoreError("Could not save the API key in secure credential storage.") from exc

    def delete_secret(self, account: str) -> None:
        try:
            keyring = self._keyring()
            if keyring.get_password(self._service, account) is not None:
                keyring.delete_password(self._service, account)
        except Exception as exc:
            raise CredentialStoreError("Could not clear the credential from secure storage.") from exc

    def status(self) -> CredentialStoreStatus:
        try:
            backend = self._keyring().get_keyring()
        except _UnsupportedKeyringBackendError as exc:
            return exc.status
        except Exception:
            return CredentialStoreStatus(
                available=False,
                error_message="Secure credential storage is unavailable or locked.",
            )
        return CredentialStoreStatus(available=True, backend_name=_keyring_backend_name(backend))

    @staticmethod
    def _keyring():
        try:
            import keyring
        except Exception as exc:
            raise CredentialStoreError("Python keyring is not available.") from exc
        status = _keyring_backend_status(keyring.get_keyring())
        if not status.available:
            raise _UnsupportedKeyringBackendError(status)
        return keyring


_SUPPORTED_KEYRING_BACKEND_MODULES = frozenset({
    "keyring.backends.macOS", "keyring.backends.Windows", "keyring.backends.libsecret",
})


class _UnsupportedKeyringBackendError(CredentialStoreError):
    """The installed keyring backend is not an allowed secure store; carries its status."""

    def __init__(self, status: CredentialStoreStatus) -> None:
        super().__init__("No supported secure keyring backend is available. Plaintext fallback is disabled.")
        self.status = status


def _keyring_backend_name(backend) -> str:
    return f"{backend.__class__.__module__}.{backend.__class__.__name__}"


def _keyring_backend_status(backend) -> CredentialStoreStatus:
    """Classify a keyring backend; only the allowlisted OS stores are available."""
    backend_module = backend.__class__.__module__
    backend_name = _keyring_backend_name(backend)
    if backend_module in _SUPPORTED_KEYRING_BACKEND_MODULES:
        return CredentialStoreStatus(available=True, backend_name=backend_name)
    if backend_module.endswith(".fail"):
        message = "Python keyring has no secure backend available."
    else:
        message = "No supported secure keyring backend is available. Plaintext fallback is disabled."
    return CredentialStoreStatus(available=False, backend_name=backend_name, error_message=message)


class ProviderKeyringCredentialStore(KeyringCredentialStore):
    """Provider API keys, one keyring item per provider; never project credentials.

    Constructing it on macOS yields MacOSBundledProviderCredentialStore, which
    keeps every provider key in one Keychain item.
    """

    def __new__(cls, *args, **kwargs):
        if cls is ProviderKeyringCredentialStore and sys.platform == "darwin":
            cls = MacOSBundledProviderCredentialStore
        return super().__new__(cls)

    def __init__(self, service: str = KEYRING_SERVICE) -> None:
        from exegesis_textual.services.projects import developer_preview_profile

        preview = developer_preview_profile()
        if preview is not None:
            service += ".developer-preview." + preview.name
        super().__init__(service)

    def presence(self) -> dict[str, bool]:
        presence = {}
        for account in PROVIDER_CREDENTIAL_ACCOUNTS:
            try:
                presence[account] = bool(self.get_secret(account).strip())
            except CredentialStoreError:
                presence[account] = False
        return presence


class MacOSBundledProviderCredentialStore(ProviderKeyringCredentialStore):
    """Keep provider keys together in one macOS Keychain item."""

    @contextmanager
    def _transaction(self):
        # Developer and packaged launches share the normal Keychain service.
        import fcntl

        try:
            directory = Path.home() / "Library" / "Application Support" / "Exegesis"
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock_path = directory / f".{self._service}.lock"
            with _PROVIDER_STORE_LOCK, os.fdopen(
                os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "wb"
            ) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                yield
        except OSError:
            raise CredentialStoreError("Secure credential storage is unavailable or locked.") from None

    def _load_bundle(self) -> dict[str, str] | None:
        raw = super().get_secret(PROVIDER_BUNDLE_ACCOUNT)
        if not raw:
            return None
        try:
            keys = json.loads(raw)
        except ValueError:
            raise CredentialStoreError("Saved provider keys could not be read.") from None
        if not isinstance(keys, dict) or any(
            account not in PROVIDER_CREDENTIAL_ACCOUNTS or not isinstance(value, str) or not value
            for account, value in keys.items()
        ):
            raise CredentialStoreError("Saved provider keys could not be read.")
        return keys

    def _legacy_keys(self) -> dict[str, str]:
        read = super().get_secret
        return {
            account: secret
            for account in PROVIDER_CREDENTIAL_ACCOUNTS
            if (secret := read(account))
        }

    def _write_bundle(self, keys: dict[str, str], *, exists: bool) -> None:
        try:
            # keyring's macOS setter deletes and recreates the item, losing its ACL.
            self._keyring()
            _write_macos_provider_item(self._service, json.dumps(keys), exists=exists)
        except Exception:
            raise CredentialStoreError("Could not save provider keys in secure credential storage.") from None

    def presence(self) -> dict[str, bool]:
        keys = self._load_bundle()
        if keys is None:
            with self._transaction():
                keys = self._load_bundle()
                if keys is None:
                    keys = self._legacy_keys()
                    if keys:
                        self._write_bundle(keys, exists=False)
        return {account: bool(keys.get(account, "").strip()) for account in PROVIDER_CREDENTIAL_ACCOUNTS}

    def get_secret(self, account: str) -> str:
        keys = self._load_bundle()
        return super().get_secret(account) if keys is None else keys.get(account, "")

    def set_secret(self, account: str, secret: str) -> None:
        if account not in PROVIDER_CREDENTIAL_ACCOUNTS or not secret:
            raise CredentialStoreError("Invalid provider credential.")
        with self._transaction():
            keys = self._load_bundle()
            updated = self._legacy_keys() if keys is None else dict(keys)
            updated[account] = secret
            self._write_bundle(updated, exists=keys is not None)

    def delete_secret(self, account: str) -> None:
        if account not in PROVIDER_CREDENTIAL_ACCOUNTS:
            raise CredentialStoreError("Invalid provider credential.")
        with self._transaction():
            keys = self._load_bundle()
            # Migration leaves legacy entries intact for rollback. Clear removes
            # the selected provider's legacy copy too, without touching others.
            super().delete_secret(account)
            if keys is not None and account in keys:
                del keys[account]
                self._write_bundle(keys, exists=True)


def _write_macos_provider_item(service: str, value: str, *, exists: bool) -> None:
    from ctypes import c_char_p, c_int32, c_ssize_t, c_void_p
    from keyring.backends.macOS import api

    match = dict(kSecClass=api.k_("kSecClassGenericPassword"), kSecAttrService=service,
                 kSecAttrAccount=PROVIDER_BUNDLE_ACCOUNT)
    release = api._found.CFRelease
    release.argtypes = (c_void_p,)
    release.restype = None
    create_data = api._found.CFDataCreate
    create_data.argtypes = (c_void_p, c_char_p, c_ssize_t)
    create_data.restype = c_void_p
    encoded = value.encode("utf-8")
    data = create_data(None, encoded, len(encoded))
    if not data:
        raise MemoryError("Could not prepare provider keychain data.")
    try:
        query = api.create_query(**(match if exists else dict(match, kSecValueData=c_void_p(data))))
        try:
            if exists:
                attributes = api.create_query(kSecValueData=c_void_p(data))
                try:
                    update = api._sec.SecItemUpdate
                    update.argtypes = (c_void_p, c_void_p)
                    update.restype = c_int32
                    status = update(query, attributes)
                finally:
                    release(attributes)
            else:
                status = api.SecItemAdd(query, None)
            api.Error.raise_for_status(status)
        finally:
            release(query)
    finally:
        release(data)


class InMemoryCredentialStore:
    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self._secrets = dict(initial or {})

    def get_secret(self, account: str) -> str:
        return self._secrets.get(account, "")

    def set_secret(self, account: str, secret: str) -> None:
        self._secrets[account] = secret

    def delete_secret(self, account: str) -> None:
        self._secrets.pop(account, None)

    def status(self) -> CredentialStoreStatus:
        return CredentialStoreStatus(available=True, backend_name="InMemoryCredentialStore")


class UnavailableCredentialStore:
    def __init__(self, message: str = "Secure credential storage is unavailable or locked.") -> None:
        self._message = message

    def get_secret(self, account: str) -> str:
        raise CredentialStoreError(self._message)

    def set_secret(self, account: str, secret: str) -> None:
        raise CredentialStoreError(self._message)

    def delete_secret(self, account: str) -> None:
        raise CredentialStoreError(self._message)

    def status(self) -> CredentialStoreStatus:
        return CredentialStoreStatus(available=False, error_message=self._message)


__all__ = [
    "CredentialStore",
    "CredentialStoreError",
    "CredentialStoreStatus",
    "CLAUDE_ACCOUNT",
    "GOOGLE_ACCOUNT",
    "InMemoryCredentialStore",
    "KEYRING_SERVICE",
    "KeyringCredentialStore",
    "LOCAL_OPENAI_ACCOUNT",
    "MacOSBundledProviderCredentialStore",
    "MISTRAL_ACCOUNT",
    "OPENAI_ACCOUNT",
    "PROVIDER_CREDENTIAL_ACCOUNTS",
    "ProviderKeyringCredentialStore",
    "UnavailableCredentialStore",
]
