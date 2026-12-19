"""Read-only observations and recovery plans for authenticated project images.

The store authenticates the published or staged artifacts before running a
verdict. An unavailable or unreadable source does not authorize recovery from
a raw-key image. The executor retires superseded files after an authenticated
pair is in place.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from exegesis_engine.storage._key_envelope import EnvelopeAuthenticationError

MigrationRecoveryStage = Literal[
    "published_envelope",
    "staged_envelope",
    "stale_staging",
]
MigrationRecoveryOutcome = Literal["live", "staged", "key_only", "none"]
MigrationRecoveryStep = Literal[
    "publish_staged_database",
    "flush_database",
    "flush_database_best_effort",
    "publish_staged_envelope",
    "flush_envelope_best_effort",
    "retire_superseded",
]

RECOVERY_STEPS: frozenset[str] = frozenset(MigrationRecoveryStep.__args__)  # type: ignore[attr-defined]

STAGED_PUBLICATION_FAILURE = "Cannot read or publish staged migration artifacts; preserving existing files."


@dataclass(frozen=True)
class MigrationRecoveryVerdict:
    """What assessment decided: the stage, outcome and rule, and the ordered steps to run."""

    stage: MigrationRecoveryStage
    outcome: MigrationRecoveryOutcome
    rule: str
    steps: tuple[MigrationRecoveryStep, ...]
    publication_failure: str | None = None

    def __post_init__(self) -> None:
        unknown = [step for step in self.steps if step not in RECOVERY_STEPS]
        if unknown:
            raise ValueError(f"unknown migration recovery steps: {unknown!r}")


# Stage 1: the published envelope exists.
LIVE_PAIR = MigrationRecoveryVerdict(
    "published_envelope", "live", "authenticated_pair", ("retire_superseded",)
)
KEY_ONLY_PAIR = MigrationRecoveryVerdict(
    "published_envelope", "key_only", "authenticated_envelope_without_database", ("retire_superseded",)
)
PROMOTE_STAGED_DATABASE = MigrationRecoveryVerdict(
    "published_envelope",
    "staged",
    "authenticated_staged_database",
    ("publish_staged_database", "flush_database_best_effort", "retire_superseded"),
)
# Stage 2: only the staged envelope exists.
def publish_staged_pair(*, promote_database: bool) -> MigrationRecoveryVerdict:
    """Publish an authenticated staged envelope, first promoting the staged database it reads."""
    database_steps: tuple[MigrationRecoveryStep, ...] = (
        ("publish_staged_database", "flush_database") if promote_database else ()
    )
    return MigrationRecoveryVerdict(
        "staged_envelope",
        "staged",
        "authenticated_staged_database" if promote_database else "authenticated_staged_envelope",
        database_steps + ("publish_staged_envelope", "flush_envelope_best_effort", "retire_superseded"),
        publication_failure=STAGED_PUBLICATION_FAILURE,
    )


NOTHING_TO_RECOVER = MigrationRecoveryVerdict("stale_staging", "none", "nothing_staged", ())


# Observations: what assessment saw when it read each artifact.
EnvelopeState = Literal["unreadable", "malformed", "authentication_failed", "authenticated"]
CiphertextState = Literal["unreadable", "unauthenticated", "authenticated"]


def _require_cause(state: str, cause: Exception | None, *, success: str) -> None:
    if state == success and cause is not None:
        raise ValueError(f"a {success} observation has no cause")
    if state != success and cause is None:
        raise ValueError(f"a {state} observation must keep the exception that decided it")


@dataclass(frozen=True)
class EnvelopeObservation:
    """The state of a published or staged envelope pair; the project root key stays with the store."""

    state: EnvelopeState
    cause: Exception | None = None
    rejected_credential: EnvelopeAuthenticationError | None = None

    def __post_init__(self) -> None:
        _require_cause(self.state, self.cause, success="authenticated")


@dataclass(frozen=True)
class CiphertextObservation:
    """The state of an encrypted database artifact read under one key."""

    state: CiphertextState
    cause: Exception | None = None

    def __post_init__(self) -> None:
        _require_cause(self.state, self.cause, success="authenticated")


AUTHENTICATED_CIPHERTEXT = CiphertextObservation("authenticated")


def authenticated_envelope(
    rejected_credentials: Sequence[EnvelopeAuthenticationError],
) -> EnvelopeObservation:
    """An envelope that yielded the project root key, keeping any credential rejected on the way."""
    return EnvelopeObservation(
        "authenticated",
        rejected_credential=rejected_credentials[0] if rejected_credentials else None,
    )


def envelope_failure(
    exc: Exception,
    rejected_credentials: Sequence[EnvelopeAuthenticationError],
) -> EnvelopeObservation:
    """Classify the exception that stopped reading or authenticating an envelope.

    ``OSError`` is checked first, so an unreadable envelope stays unreadable
    even after a credential was rejected.  The caller refuses a foreign
    ``project_id`` before classifying.
    """
    rejected = rejected_credentials[0] if rejected_credentials else None
    state: EnvelopeState
    if isinstance(exc, OSError):
        state = "unreadable"
    elif isinstance(exc, EnvelopeAuthenticationError):
        state = "authentication_failed"
    else:
        state = "malformed"
    return EnvelopeObservation(state, exc, rejected)


def ciphertext_failure(exc: OSError | ValueError) -> CiphertextObservation:
    """``OSError`` means the artifact could not be read; ``ValueError`` that it does not decrypt."""
    return CiphertextObservation("unreadable" if isinstance(exc, OSError) else "unauthenticated", exc)
