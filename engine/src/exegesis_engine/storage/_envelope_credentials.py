"""Which credentials an open tries against a key-envelope pair, and what they prove.

The constructor authenticates a key-envelope pair in two places: interrupted
migration recovery (the published envelope and a staged envelope) and the
final open that follows it.  Both select and accept credentials through this
one policy; each caller keeps only how it reports the result.  Read-only
diagnostics deliberately keep their
own one-valid-credential policy and do not use this module.

Selection (:func:`select_envelope_credentials`):

- the password and recovery key supplied to the open are tried as given;
- with neither supplied, the resolved open password is tried alone, and
  nothing is tried when it cannot be resolved.

Acceptance (:func:`accept_envelope_credentials`) tries the password against
``password_envelope`` and then the recovery key against
``recovery_envelope``.  Both are always tried, in that order.  An exception
of one of the caller's ``rejection_types`` is a rejection of that credential;
anything else propagates from the unwrap unchanged, after every rejection
seen so far has been handed to the caller's ``record`` hook.  The outcome is
decided by the first rule that applies:

======================  =====================================================
``rejected``            a credential was rejected and both were supplied
                        explicitly: an explicit pair must authenticate in
                        full (rule ``explicit_pair_rejected``)
``mismatch``            both credentials unwrapped, but to different project
                        root keys (rule ``different_project_root_keys``)
``authenticated``       a credential unwrapped; the password's key is kept
                        when both did, and a rejection of the other one stays
                        on the record (rule ``credential_authenticated``)
``rejected``            nothing unwrapped and a credential was rejected
                        (rule ``every_credential_rejected``)
``no_credential``       there was nothing to try (rule ``no_credential``)
======================  =====================================================

In the constructor a credential counts as explicit exactly when it was
supplied, so two credentials are tried only as an explicit pair, and every
supplied credential must authenticate.

This module reads no file and resolves no credential itself.
"""

from __future__ import annotations

import hmac
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

EnvelopeName = Literal["password_envelope", "recovery_envelope"]
CredentialName = Literal["password", "recovery_key"]
CredentialOutcome = Literal["authenticated", "rejected", "mismatch", "no_credential"]

PROJECT_ROOT_KEY_MISMATCH = "password and recovery envelopes do not unwrap the same project root key"


@dataclass(frozen=True)
class CredentialSelection:
    """The credentials an open tries, and whether they were supplied explicitly."""

    password: str | bytes | None = field(repr=False)
    recovery_key: str | bytes | None = field(repr=False)
    explicit: bool
    explicit_pair: bool


@dataclass(frozen=True)
class CredentialRejection:
    """One credential the envelope pair rejected, and the exception that rejected it."""

    envelope: EnvelopeName
    error: Exception


@dataclass(frozen=True)
class CredentialAcceptance:
    """What the selected credentials proved; the project root key is never shown in ``repr``."""

    outcome: CredentialOutcome
    rule: str
    rejections: tuple[CredentialRejection, ...] = ()
    project_root_key: bytes | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (self.outcome == "authenticated") != (self.project_root_key is not None):
            raise ValueError("only an authenticated acceptance carries the project root key")
        if self.outcome == "rejected" and not self.rejections:
            raise ValueError("a rejected acceptance names its rejections")
        if self.outcome in ("mismatch", "no_credential") and self.rejections:
            raise ValueError(f"a {self.outcome} acceptance has no rejections")

    @property
    def first_rejection(self) -> CredentialRejection | None:
        return self.rejections[0] if self.rejections else None


def select_envelope_credentials(
    *,
    password: str | bytes | None,
    recovery_key: str | bytes | None,
    explicit_password: bool,
    explicit_recovery_key: bool,
    resolve_password: Callable[[], str | bytes],
) -> CredentialSelection:
    """Pick the credentials to try: those supplied, else the resolved open password.

    A ``resolve_password`` that raises leaves nothing to try; its error is
    not reported here (the open that follows says what is missing).
    """
    if password is None and recovery_key is None:
        try:
            password = resolve_password()
        except Exception:
            password = None
    return CredentialSelection(
        password=password,
        recovery_key=recovery_key,
        explicit=explicit_password or explicit_recovery_key,
        explicit_pair=explicit_password and explicit_recovery_key,
    )


_ATTEMPTS: tuple[tuple[str, EnvelopeName, CredentialName], ...] = (
    ("password", "password_envelope", "password"),
    ("recovery_key", "recovery_envelope", "recovery_key"),
)


def accept_envelope_credentials(
    envelopes: Mapping[str, Any],
    selection: CredentialSelection,
    *,
    unwrap: Callable[[Any, str | bytes], bytes],
    rejection_types: tuple[type[Exception], ...],
    check_secret: Callable[[str | bytes, CredentialName], None] | None = None,
    record: Callable[[CredentialRejection], None] | None = None,
) -> CredentialAcceptance:
    """Try each selected credential against its envelope and decide what they proved.

    ``check_secret``, when given, runs before each unwrap and inside the same
    rejection handling.  ``record`` receives each rejection as it happens.
    See the module docstring for the rules and their order.
    """
    unwrapped: dict[EnvelopeName, bytes] = {}
    rejections: list[CredentialRejection] = []
    for attribute, envelope_name, credential_name in _ATTEMPTS:
        secret = getattr(selection, attribute)
        if secret is None:
            continue
        try:
            if check_secret is not None:
                check_secret(secret, credential_name)
            unwrapped[envelope_name] = unwrap(envelopes[envelope_name], secret)
        except rejection_types as exc:
            rejection = CredentialRejection(envelope_name, exc)
            rejections.append(rejection)
            if record is not None:
                record(rejection)

    if rejections and selection.explicit_pair:
        return CredentialAcceptance("rejected", "explicit_pair_rejected", tuple(rejections))
    by_password = unwrapped.get("password_envelope")
    by_recovery = unwrapped.get("recovery_envelope")
    if by_password is not None and by_recovery is not None:
        if not hmac.compare_digest(by_password, by_recovery):
            return CredentialAcceptance("mismatch", "different_project_root_keys")
    project_root_key = by_password if by_password is not None else by_recovery
    if project_root_key is not None:
        return CredentialAcceptance(
            "authenticated", "credential_authenticated", tuple(rejections), project_root_key
        )
    if rejections:
        return CredentialAcceptance("rejected", "every_credential_rejected", tuple(rejections))
    return CredentialAcceptance("no_credential", "no_credential")
