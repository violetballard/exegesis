"""Device-authorization lifecycle transitions: admission, retirement, recovery.

A device authorization moves through one of these transitions.  Each keeps
its own policy; only the repeated arithmetic and record shapes live here.

===============  ====================  ====================  =====================
Transition       Old row               New row               Audit events (order)
===============  ====================  ====================  =====================
authorize        none                  active                device.authorized
revoke           active -> revoked     none                  device.revoked
supersede        active -> superseded  active (replacement)  device.authorized,
                                                             device.superseded
local recovery   no active row:        active (local key)    as authorize, or as
                 bootstrap; one                              supersede
                 active row: supersede
                 it; several: refuse
===============  ====================  ====================  =====================

Retirement (revoke and supersede) shares one cutoff discipline:

* **Requested cutoffs.**  An explicit ``cutoff_sequence_number`` or
  ``cutoff_hlc`` argument wins.  Otherwise caller metadata may carry one under
  ``cutoff_*`` first, then the stored ``revocation_cutoff_*`` key
  (:data:`CUTOFF_SEQUENCE_KEYS`, :data:`CUTOFF_HLC_KEYS`).  A sequence must be
  a non-negative integer; an HLC goes through the store's canonical HLC check.
* **Accepted-event chronology.**  Every canonical mutation already accepted
  under the authorization must be strictly earlier than the retirement time,
  and the requested cutoffs may not fall below the highest accepted sequence
  or HLC (:func:`accepted_mutation_bounds`,
  :func:`require_cutoffs_cover_accepted`).  The HLC comparison is lexical,
  which is exact for the fixed-width canonical HLC form.
* **Default sequence cutoff.**  With no requested sequence the cutoff is the
  device's last recorded sequence (0 without a row), raised to the highest
  accepted sequence (:func:`default_cutoff_sequence`).
* **Stored metadata.**  The retired row keeps its stored (support-safe)
  metadata plus the effective cutoffs.  Revocation also merges the caller's
  metadata into the retired row; supersession gives the caller's metadata to
  the replacement row only (:func:`retirement_metadata`).

What stays deliberately different between revoke and supersede, and stays in
:mod:`exegesis_engine.storage.sqlite_store`:

* the created-at check: revocation refuses a timestamp it cannot parse,
  supersession only compares two parsable timestamps;
* supersession may take its time from ``metadata["superseded_at"]``;
* revocation's returned record keeps the row's stored
  ``superseded_by_authorization_id`` while its audit payload records ``None``;
* the old row's metadata is serialized with ``if merged else None`` on revoke
  and always on supersede;
* the conflict check: supersession excludes the row it retires and its
  refusal omits admission's "Supersede or revoke it first." hint (one query,
  :func:`active_binding_conflict_query`, and one message,
  :meth:`ActiveBindingConflict.message`);
* every other error message, which stays in the store.

Local recovery reads its target and stable principal in one connection and
then runs the supersession, which opens its own transaction and re-validates
the target; :func:`choose_local_recovery_target` only names the choice.
Bootstrap (no active row) happens inside the first connection.  Neither reads
entitlements: device authorization is separate evidence from licensing or
consent.

Every transition reports a typed :class:`AuthorizationTransitionResult`: its
kind, the :class:`RetiredAuthorizationRecord` it retired and the
:class:`ActiveAuthorizationRecord` it admitted.  The public store methods
return exactly the dicts and pairs they always returned, through
:meth:`AuthorizationTransitionResult.as_revocation_result` and
:meth:`AuthorizationTransitionResult.as_pair`.  The read side (the current row
versus the historical timeline) lives in
:mod:`exegesis_engine.storage._device_authorization_views`.

Everything here is pure: no database, filesystem, environment or key access.
The store keeps every read, runs the conflict query, keeps the INSERT/UPDATE
order, the audit events and the caller's connection, and calls these helpers
in the original validation order so a refusal still precedes every write.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping, Sequence


#: Caller-metadata keys that may carry a requested sequence cutoff, in order.
CUTOFF_SEQUENCE_KEYS: tuple[str, ...] = ("cutoff_sequence_number", "revocation_cutoff_sequence")
#: Caller-metadata keys that may carry a requested HLC cutoff, in order.
CUTOFF_HLC_KEYS: tuple[str, ...] = ("cutoff_hlc", "revocation_cutoff_hlc")


def _first_present(metadata: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        value = metadata.get(key)
        if value is not None:
            return value
    return None


def _is_non_negative_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def requested_cutoff_sequence(
    cutoff_sequence_number: object,
    metadata: object,
) -> int | None:
    """Return the requested sequence cutoff, or ``None`` to use the default."""
    if cutoff_sequence_number is not None:
        if not _is_non_negative_int(cutoff_sequence_number):
            raise TypeError("cutoff_sequence_number must be a non-negative integer")
        return cutoff_sequence_number  # type: ignore[return-value]
    if metadata and isinstance(metadata, dict):
        meta_cutoff = _first_present(metadata, CUTOFF_SEQUENCE_KEYS)
        if meta_cutoff is not None:
            if not _is_non_negative_int(meta_cutoff):
                raise TypeError("cutoff_sequence_number must be a non-negative integer")
            return meta_cutoff
    return None


def requested_cutoff_hlc(
    cutoff_hlc: object,
    metadata: object,
    normalize_hlc: Callable[[object], str],
) -> str | None:
    """Return the requested canonical HLC cutoff, or ``None`` for no cutoff."""
    if cutoff_hlc is not None:
        return normalize_hlc(cutoff_hlc)
    if metadata and isinstance(metadata, dict):
        meta_hlc = _first_present(metadata, CUTOFF_HLC_KEYS)
        if meta_hlc is not None:
            return normalize_hlc(meta_hlc)
    return None


@dataclass(frozen=True)
class AcceptedMutationBounds:
    """Highest sequence and HLC among mutations accepted under one authorization."""

    max_sequence: int | None
    max_hlc: str | None


def accepted_mutation_bounds(
    accepted_events: Iterable[Sequence[Any]],
    transition_dt: datetime | None,
    transition_field: str,
    transition_value: str,
    parse_timestamp: Callable[[object], datetime | None],
) -> AcceptedMutationBounds:
    """Refuse a retirement not strictly after every accepted mutation; return maxima.

    ``accepted_events`` rows are ``(timestamp, sequence, hlc)``.  An event
    timestamp that does not parse is skipped for the chronology check but
    still counts toward the maxima.
    """
    max_accepted_seq = None
    max_accepted_hlc = None
    for ev_ts, ev_seq, ev_hlc in accepted_events:
        ev_dt = parse_timestamp(ev_ts)
        if ev_dt is not None and transition_dt is not None and transition_dt <= ev_dt:
            raise ValueError(
                f"{transition_field} ({transition_value}) cannot be earlier than or equal to "
                f"accepted mutation timestamp ({ev_ts})"
            )
        if ev_seq is not None:
            if max_accepted_seq is None or ev_seq > max_accepted_seq:
                max_accepted_seq = ev_seq
        if ev_hlc is not None:
            if max_accepted_hlc is None or ev_hlc > max_accepted_hlc:
                max_accepted_hlc = ev_hlc
    return AcceptedMutationBounds(max_accepted_seq, max_accepted_hlc)


def require_cutoffs_cover_accepted(
    transition_label: str,
    cutoff_sequence_number: int | None,
    cutoff_hlc: str | None,
    bounds: AcceptedMutationBounds,
) -> None:
    """Refuse requested cutoffs below an already accepted mutation.

    ``transition_label`` is ``"revocation"`` or ``"supersession"``.
    """
    max_accepted_seq = bounds.max_sequence
    max_accepted_hlc = bounds.max_hlc
    if (
        cutoff_sequence_number is not None
        and max_accepted_seq is not None
        and cutoff_sequence_number < max_accepted_seq
    ):
        raise ValueError(
            f"{transition_label} cutoff sequence ({cutoff_sequence_number}) cannot be less than "
            f"accepted mutation sequence ({max_accepted_seq})"
        )
    if cutoff_hlc is not None and max_accepted_hlc is not None and cutoff_hlc < max_accepted_hlc:
        raise ValueError(
            f"{transition_label} cutoff hlc ({cutoff_hlc}) cannot be earlier than "
            f"accepted mutation hlc ({max_accepted_hlc})"
        )


def default_cutoff_sequence(
    last_sequence_row: Sequence[Any] | None,
    bounds: AcceptedMutationBounds,
) -> int:
    """Return the device's last sequence (0 without one), raised to the accepted maximum."""
    cutoff = (
        int(last_sequence_row[0])
        if last_sequence_row and last_sequence_row[0] is not None
        else 0
    )
    if bounds.max_sequence is not None and bounds.max_sequence > cutoff:
        cutoff = bounds.max_sequence
    return cutoff


def retirement_metadata(
    stored_metadata: Mapping[str, Any],
    caller_metadata: Mapping[str, Any] | None,
    cutoff_sequence_number: int,
    cutoff_hlc: str | None,
) -> dict[str, Any]:
    """Return the retired row's metadata: stored, then caller (if any), then cutoffs."""
    merged = dict(stored_metadata)
    if caller_metadata and isinstance(caller_metadata, dict):
        merged.update(caller_metadata)
    merged["revocation_cutoff_sequence"] = cutoff_sequence_number
    if cutoff_hlc:
        merged["revocation_cutoff_hlc"] = cutoff_hlc
    return merged


@dataclass(frozen=True)
class RetirementTransition:
    """The planned change to an active authorization being revoked or superseded.

    ``superseded_by_authorization_id`` is what this transition writes (``None``
    for revocation, which leaves the stored column untouched).
    """

    status: str
    retired_at: str
    reason: str | None
    superseded_by_authorization_id: str | None
    cutoff_sequence: int
    cutoff_hlc: str | None
    metadata: dict[str, Any]


@dataclass(frozen=True)
class StoredAuthorizationIdentity:
    """The immutable identity columns of a stored authorization row."""

    authorization_id: str
    author_principal_id: Any
    device_instance_id: Any
    public_key_fingerprint: Any
    device_name: Any
    created_at: Any


@dataclass(frozen=True)
class RetiredAuthorizationRecord:
    """The audit/return shape of a retired (revoked or superseded) authorization.

    ``superseded_by_authorization_id`` is explicit because revocation's audit
    payload and its returned record report it differently.  :meth:`as_dict`
    shares the transition's metadata dict rather than copying it, as the
    audit payload and the returned record always shared it.
    """

    identity: StoredAuthorizationIdentity
    transition: RetirementTransition
    superseded_by_authorization_id: str | None

    def as_dict(self) -> dict[str, Any]:
        identity = self.identity
        transition = self.transition
        return {
            "authorization_id": identity.authorization_id,
            "author_principal_id": identity.author_principal_id,
            "device_instance_id": identity.device_instance_id,
            "public_key_fingerprint": identity.public_key_fingerprint,
            "device_name": identity.device_name,
            "status": transition.status,
            "created_at": identity.created_at,
            "revoked_at": transition.retired_at,
            "revocation_reason": transition.reason,
            "superseded_by_authorization_id": self.superseded_by_authorization_id,
            "revocation_cutoff_sequence": transition.cutoff_sequence,
            "revocation_cutoff_hlc": transition.cutoff_hlc,
            "metadata": transition.metadata,
        }


@dataclass(frozen=True)
class ActiveAuthorizationRecord:
    """The audit/return shape of a newly admitted active authorization.

    :meth:`as_dict` returns a fresh dict with its own metadata copy on every
    call, so the audit payload and the returned record never share one.
    """

    authorization_id: str
    author_principal_id: str
    device_instance_id: str
    public_key_fingerprint: str
    device_public_key: str
    device_name: str | None
    created_at: str
    metadata: Mapping[str, Any] | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "authorization_id": self.authorization_id,
            "author_principal_id": self.author_principal_id,
            "device_instance_id": self.device_instance_id,
            "public_key_fingerprint": self.public_key_fingerprint,
            "device_public_key": self.device_public_key,
            "device_name": self.device_name,
            "status": "active",
            "created_at": self.created_at,
            "revoked_at": None,
            "revocation_reason": None,
            "superseded_by_authorization_id": None,
            "metadata": dict(self.metadata) if self.metadata else {},
        }


#: Transition kinds an :class:`AuthorizationTransitionResult` can report.
TRANSITION_AUTHORIZED = "authorized"
TRANSITION_REVOKED = "revoked"
TRANSITION_SUPERSEDED = "superseded"
#: Local recovery with no active authorization admitted the local key.
TRANSITION_LOCAL_BOOTSTRAP = "local_bootstrap"


@dataclass(frozen=True)
class AuthorizationTransitionResult:
    """What one lifecycle transition did: which kind, what it retired, what it admitted.

    The public store methods return exactly the shapes they always returned:
    ``authorize_device`` the admitted dict, ``revoke_device_authorization``
    the retired dict (:meth:`as_revocation_result`), and
    ``supersede_device_authorization`` / ``reauthorize_local_device`` the
    ``(retired, admitted)`` pair with ``{}`` for nothing retired
    (:meth:`as_pair`).
    """

    kind: str
    retired: RetiredAuthorizationRecord | None
    admitted: ActiveAuthorizationRecord | None

    def as_revocation_result(self) -> dict[str, Any]:
        if self.retired is None:
            raise ValueError(f"{self.kind} transition retired no authorization")
        return self.retired.as_dict()

    def as_pair(self) -> tuple[dict[str, Any], dict[str, Any]]:
        if self.admitted is None:
            raise ValueError(f"{self.kind} transition admitted no authorization")
        retired = self.retired.as_dict() if self.retired is not None else {}
        return retired, self.admitted.as_dict()


_ACTIVE_BINDING_CONFLICT_SQL = """
    SELECT authorization_id, author_principal_id, device_instance_id
    FROM device_authorizations
    WHERE (
        device_instance_id = ?
        OR public_key_fingerprint = ?
        OR device_public_key = ?
    ) AND status = 'active'
"""


def active_binding_conflict_query(
    device_instance_id: str,
    public_key_fingerprint: str,
    device_public_key: str,
    excluding_authorization_id: str | None,
) -> tuple[str, tuple[Any, ...]]:
    """The one query for an active row bound to the same device ID, fingerprint or key.

    Admission checks every active row; supersession passes the authorization
    it is retiring as ``excluding_authorization_id``.
    """
    params: tuple[Any, ...] = (device_instance_id, public_key_fingerprint, device_public_key)
    if excluding_authorization_id is None:
        return _ACTIVE_BINDING_CONFLICT_SQL, params
    return (
        _ACTIVE_BINDING_CONFLICT_SQL + "      AND authorization_id != ?\n",
        params + (excluding_authorization_id,),
    )


@dataclass(frozen=True)
class ActiveBindingConflict:
    """An active authorization already bound to the device being admitted."""

    authorization_id: Any
    author_principal_id: Any
    device_instance_id: Any

    def message(self, transition_kind: str) -> str:
        """The refusal text; admission adds the supersede-or-revoke hint."""
        text = (
            f"Conflicting active authorization '{self.authorization_id}' already exists for device "
            f"'{self.device_instance_id}' / principal '{self.author_principal_id}'."
        )
        if transition_kind == TRANSITION_AUTHORIZED:
            text += " Supersede or revoke it first."
        return text


@dataclass(frozen=True)
class LocalRecoveryTarget:
    """The active authorization local recovery will supersede, and its principal."""

    authorization_id: Any
    stable_principal_id: Any


def choose_local_recovery_target(
    active_rows: Sequence[Sequence[Any]],
) -> LocalRecoveryTarget | None:
    """Pick the single active ``(authorization_id, principal)`` row to supersede.

    ``None`` means no active authorization (bootstrap the local key); more
    than one is ambiguous and refused rather than guessed.
    """
    if not active_rows:
        return None
    if len(active_rows) > 1:
        raise ValueError(
            "Multiple active device authorizations exist; specify old_authorization_id to supersede"
        )
    return LocalRecoveryTarget(active_rows[0][0], active_rows[0][1])
