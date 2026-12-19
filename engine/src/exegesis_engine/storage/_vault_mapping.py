"""Reconcile caller-owned vault mappings with canonical metadata in memory."""

from __future__ import annotations

from collections import UserString
from collections.abc import Mapping as AbstractMapping

from exegesis_engine.storage._json_values import (
    _has_non_finite_float,
    _mapping_wrapper_exposes_non_plain_json_shape,
    _payload_as_plain_dict,
    _safe_json_value,
)


def _project_name_text(project_name: object) -> str | None:
    if isinstance(project_name, str):
        return project_name
    if isinstance(project_name, UserString):
        return str(project_name)
    return None


def _vault_payload_needs_recovery_marker_sync(original_payload: object, payload: object) -> bool:
    """Return ``True`` when a wrapper still needs its recovery marker cleared."""

    if not isinstance(original_payload, AbstractMapping) or not isinstance(payload, dict):
        return False
    try:
        marker_sentinel = object()
        original_payload_snapshot = _payload_as_plain_dict(original_payload)
        # Compare every marker view the wrapper exposes -- both the
        # iteration-visible snapshot and a direct ``.get()`` -- against the
        # canonical payload. A wrapper whose backing store disagrees with its
        # own iteration view (hides the marker from ``__iter__`` or exposes a
        # divergent stale value) must still trigger reconciliation.
        payload_marker = payload.get("recovered_from", marker_sentinel)
        observed_markers = [original_payload.get("recovered_from", marker_sentinel)]
        if original_payload_snapshot is not None:
            observed_markers.append(
                original_payload_snapshot.get("recovered_from", marker_sentinel)
            )
        present_markers = [
            marker for marker in observed_markers if marker is not marker_sentinel
        ]
        if present_markers:
            return any(marker != payload_marker for marker in present_markers)
        return marker_sentinel != payload_marker
    except Exception:
        return True


def _sync_vault_payload_mapping_wrapper(
    original_payload: object | None,
    payload: object,
    *,
    preserve_equivalent_raw_wrapper: bool = False,
) -> None:
    """Copy a rewritten payload back into a caller-owned mapping wrapper."""

    if original_payload is None or original_payload is payload or not isinstance(payload, dict):
        return
    try:
        original_payload_snapshot = _payload_as_plain_dict(original_payload)
        needs_marker_sync = _vault_payload_needs_recovery_marker_sync(original_payload, payload)
        if preserve_equivalent_raw_wrapper:
            if original_payload_snapshot == payload and not needs_marker_sync:
                return
        elif (
            original_payload_snapshot == payload
            and not needs_marker_sync
            # A non-``str`` top-level key (e.g. a ``str`` subclass) serializes as
            # its plain ``str`` base, so the wrapper diverges from disk even when
            # dict equality and the marker views agree -- the shared guard
            # normalizes it rather than skipping reconciliation. Only a mapping
            # yields a snapshot equal to ``payload``, so the isinstance test
            # narrows the type without changing which wrappers reach the guard.
            and isinstance(original_payload, AbstractMapping)
            and not _mapping_wrapper_exposes_non_plain_json_shape(original_payload)
        ):
            return
    except Exception:
        pass
    try:
        safe_payload = _safe_json_value(payload) if _has_non_finite_float(payload) else payload
        if safe_payload is not payload and isinstance(safe_payload, dict):
            payload = safe_payload
        original_payload.clear()
        original_payload.update(payload)
    except Exception:
        pass


def _sync_recoverable_vault_payload_mapping_wrapper(
    original_payload: object | None,
    payload: object,
) -> None:
    """Force a recoverable auxiliary payload snapshot back into a wrapper."""

    if original_payload is None or original_payload is payload or not isinstance(payload, dict):
        return
    try:
        cleaned_payload = dict(
            _safe_json_value(
                {
                    key: _project_name_text(value) if key == "project_name" and _project_name_text(value) is not None else value
                    for key, value in payload.items()
                    if key != "recovered_from"
                }
            )
        )
    except Exception:
        cleaned_payload = dict(_safe_json_value(payload))
    _sync_vault_payload_mapping_wrapper(
        original_payload,
        cleaned_payload,
        preserve_equivalent_raw_wrapper=False,
    )
    if isinstance(original_payload, AbstractMapping) and type(original_payload) is not dict:
        try:
            original_payload.clear()  # type: ignore[union-attr]
            original_payload.update(cleaned_payload)  # type: ignore[union-attr]
        except Exception:
            pass
