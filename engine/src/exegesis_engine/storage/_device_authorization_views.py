"""Device-authorization read views: the current row and the historical timeline.

Two public readers describe a device authorization, from two different
sources of truth, and stay separate on purpose:

=====================  ==============================  ==============================
                       Current view                    Historical view
=====================  ==============================  ==============================
Source                 the ``device_authorizations``   ``device.authorized``,
                       row as it is now                ``device.revoked`` and
                                                       ``device.superseded`` audit
                                                       payloads, as written
Readers                ``get_device_authorization``,   ``get_device_authorization_
                       ``get_device_authorizations``   history``
                       (and its snapshots alias)
Typed record           :class:`CurrentDeviceAuthor-    :class:`DeviceAuthorization-
                       ization`                        HistoryEntry`
Device public key      not shown                       shown (admission events)
Revocation cutoffs     shown (stored columns)          not shown (they are in the
                                                       retirement payload metadata)
``status``             the stored column               the payload's, else derived
                                                       from the event type
``created_at``         the stored column               the payload's, else the event
                                                       timestamp
``metadata``           the stored JSON, decoded; an    the payload's ``metadata`` if
                       empty or undecodable value      it is a dict, else ``{}``
                       reads as ``{}``
Unreadable entries     none (every row is returned)    a payload that is not a JSON
                                                       object is skipped
=====================  ==============================  ==============================

The two can disagree, and that is intended: a revocation's audit payload
records the successor it wrote (none), while the current row keeps whatever
the stored column says; a superseded authorization's current row is
``superseded`` while its earlier ``device.authorized`` event still says
``active``.  The current view answers "what is authorized now", the
historical view answers "what was recorded, in order".  Neither consults
entitlement snapshots: device authorization is separate evidence.

Both typed records project to exactly the dicts these readers have always
returned (:meth:`CurrentDeviceAuthorization.as_dict`,
:meth:`DeviceAuthorizationHistoryEntry.as_dict`), with the same keys in the
same order.

Everything here is pure: no database, filesystem, environment or key access.
The store keeps the SQL, the argument validation, the filters it pushes into
SQL and the connection.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping, Sequence


#: Columns of one current authorization row, in :class:`CurrentDeviceAuthorization` order.
STORED_AUTHORIZATION_COLUMNS: tuple[str, ...] = (
    "authorization_id",
    "author_principal_id",
    "device_instance_id",
    "public_key_fingerprint",
    "device_name",
    "status",
    "created_at",
    "revoked_at",
    "revocation_reason",
    "superseded_by_authorization_id",
    "revocation_cutoff_sequence",
    "revocation_cutoff_hlc",
    "metadata",
)

#: The ``SELECT`` list for :data:`STORED_AUTHORIZATION_COLUMNS`.
STORED_AUTHORIZATION_SELECT = ", ".join(STORED_AUTHORIZATION_COLUMNS)

#: Audit event types that make up the authorization history, with the status
#: each implies when its payload names none.
HISTORY_EVENT_STATUS: Mapping[str, str] = {
    "device.authorized": "active",
    "device.revoked": "revoked",
    "device.superseded": "superseded",
}


def decode_stored_metadata(raw: object) -> Any:
    """Decode a stored metadata column; an empty or undecodable value reads as ``{}``.

    A decodable non-object (for example a JSON list) is returned as decoded,
    as the readers always did.
    """
    try:
        return json.loads(raw) if raw else {}  # type: ignore[arg-type]
    except Exception:
        return {}


@dataclass(frozen=True)
class CurrentDeviceAuthorization:
    """One authorization row as it stands now; fields in public key order."""

    authorization_id: Any
    author_principal_id: Any
    device_instance_id: Any
    public_key_fingerprint: Any
    device_name: Any
    status: Any
    created_at: Any
    revoked_at: Any
    revocation_reason: Any
    superseded_by_authorization_id: Any
    revocation_cutoff_sequence: Any
    revocation_cutoff_hlc: Any
    metadata: Any

    @classmethod
    def from_row(cls, row: Sequence[Any]) -> "CurrentDeviceAuthorization":
        """Build from a row selected with :data:`STORED_AUTHORIZATION_SELECT`."""
        return cls(*row[:12], decode_stored_metadata(row[12]))

    def as_dict(self) -> dict[str, Any]:
        return {
            "authorization_id": self.authorization_id,
            "author_principal_id": self.author_principal_id,
            "device_instance_id": self.device_instance_id,
            "public_key_fingerprint": self.public_key_fingerprint,
            "device_name": self.device_name,
            "status": self.status,
            "created_at": self.created_at,
            "revoked_at": self.revoked_at,
            "revocation_reason": self.revocation_reason,
            "superseded_by_authorization_id": self.superseded_by_authorization_id,
            "revocation_cutoff_sequence": self.revocation_cutoff_sequence,
            "revocation_cutoff_hlc": self.revocation_cutoff_hlc,
            "metadata": self.metadata,
        }


def history_event_status(payload_status: object, event_type: str) -> Any:
    """The payload's status, else the one the event type implies."""
    return payload_status or HISTORY_EVENT_STATUS.get(event_type, "active")


@dataclass(frozen=True)
class DeviceAuthorizationHistoryEntry:
    """One recorded authorization event; fields in public key order."""

    event_id: Any
    event_type: Any
    authorization_id: Any
    author_principal_id: Any
    device_instance_id: Any
    public_key_fingerprint: Any
    device_public_key: Any
    device_name: Any
    status: Any
    created_at: Any
    revoked_at: Any
    revocation_reason: Any
    superseded_by_authorization_id: Any
    metadata: Any
    timestamp: Any

    @classmethod
    def from_audit_event(
        cls,
        event_id: Any,
        event_type: Any,
        timestamp: Any,
        payload_raw: object,
    ) -> "DeviceAuthorizationHistoryEntry | None":
        """Build from one audit row; ``None`` when the payload is not a JSON object."""
        try:
            payload = json.loads(payload_raw) if isinstance(payload_raw, str) else payload_raw
            if not isinstance(payload, dict):
                return None
        except Exception:
            return None
        meta = payload.get("metadata")
        if not isinstance(meta, dict):
            meta = {}
        return cls(
            event_id=event_id,
            event_type=event_type,
            authorization_id=payload.get("authorization_id"),
            author_principal_id=payload.get("author_principal_id"),
            device_instance_id=payload.get("device_instance_id"),
            public_key_fingerprint=payload.get("public_key_fingerprint"),
            device_public_key=payload.get("device_public_key"),
            device_name=payload.get("device_name"),
            status=history_event_status(payload.get("status"), event_type),
            created_at=payload.get("created_at") or timestamp,
            revoked_at=payload.get("revoked_at"),
            revocation_reason=payload.get("revocation_reason"),
            superseded_by_authorization_id=payload.get("superseded_by_authorization_id"),
            metadata=meta,
            timestamp=timestamp,
        )

    def matches(
        self,
        *,
        author_principal_id: str | None,
        device_instance_id: str | None,
        authorization_id: str | None,
    ) -> bool:
        """Exact-match filters; ``None`` means unfiltered."""
        if author_principal_id is not None and self.author_principal_id != author_principal_id:
            return False
        if device_instance_id is not None and self.device_instance_id != device_instance_id:
            return False
        if authorization_id is not None and self.authorization_id != authorization_id:
            return False
        return True

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "authorization_id": self.authorization_id,
            "author_principal_id": self.author_principal_id,
            "device_instance_id": self.device_instance_id,
            "public_key_fingerprint": self.public_key_fingerprint,
            "device_public_key": self.device_public_key,
            "device_name": self.device_name,
            "status": self.status,
            "created_at": self.created_at,
            "revoked_at": self.revoked_at,
            "revocation_reason": self.revocation_reason,
            "superseded_by_authorization_id": self.superseded_by_authorization_id,
            "metadata": self.metadata,
            "timestamp": self.timestamp,
        }
