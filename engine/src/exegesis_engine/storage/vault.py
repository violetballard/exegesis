from __future__ import annotations

import functools
import json
import os
import shutil
from collections.abc import Mapping as AbstractMapping, MutableMapping as AbstractMutableMapping
from pathlib import Path

from exegesis_engine.storage.audit_log import (
    append_audit_record,
    audit_log_path,
    utc_now_iso,
)
from exegesis_engine.storage._json_values import (
    _as_plain_str,
    _canonical_json_dumps,
    _payload_as_plain_dict,
    _payload_has_non_plain_json_shapes,
    _safe_json_value,
)
from exegesis_engine.storage._corrupt_artifacts import (
    corrupt_artifact_path_for as _corrupt_artifact_path_for,
    fsync_file_path as _fsync_file_path,
    fsync_parent_path as _fsync_parent_path,
    is_directory_snapshot_bytes as _is_directory_snapshot_bytes,
    quarantine_blocking_corrupt_artifact as _quarantine_blocking_corrupt_artifact,
    quarantine_corrupt_artifact as _quarantine_corrupt_artifact,
    restore_corrupt_artifact_bytes as _restore_corrupt_artifact_bytes,
    restore_corrupt_artifact_snapshots as _restore_corrupt_artifact_snapshots,
    snapshot_corrupt_artifact_bytes as _snapshot_corrupt_artifact_bytes,
    staged_write_temp_path as _staged_write_temp_path,
    state_root_uses_symlink_alias as _path_uses_symlink_alias,
)
from exegesis_engine.storage._project_name import validate_project_name as validate_project_name
from exegesis_engine.storage._regular_file_reads import (
    NotRegularFileError,
    read_regular_file_bytes,
)
from exegesis_engine.storage.recovered_timestamp import parse_recovered_timestamp
from exegesis_engine.storage._vault_mapping import (
    _project_name_text,
    _sync_recoverable_vault_payload_mapping_wrapper,
    _sync_vault_payload_mapping_wrapper,
    _vault_payload_needs_recovery_marker_sync as _vault_payload_needs_recovery_marker_sync,
)

def _read_vault_file_bytes(path: Path, *, allow_symlink: bool = False) -> bytes:
    """Read metadata only from a regular descriptor without waiting on a FIFO."""

    try:
        return read_regular_file_bytes(path, follow_symlink=allow_symlink)
    except NotRegularFileError:
        raise OSError("vault metadata is not a regular file") from None


def _payload_project_name_is_missing_or_blank(payload: object) -> bool:
    """Return ``True`` when a vault payload omits or blanks ``project_name``."""

    payload = _payload_as_plain_dict(payload)
    if payload is None:
        return False
    project_name = payload.get("project_name")
    if project_name is None:
        return True
    return _project_name_is_blank(project_name)


def _project_name_is_blank(project_name: object) -> bool:
    """Observation: a present text ``project_name`` that is empty or whitespace."""

    project_name_text = _project_name_text(project_name)
    return project_name_text is not None and not project_name_text.strip()


# Payload predicates below share these observations but keep their own
# policies: whether a recovery marker disqualifies the payload, whether a
# missing name counts or only a blank one, and whether ``updated_at`` must
# itself be recoverable. They are deliberately not merged into one validator.
_CALLER_REPAIRABLE_FIELDS = ("project_name", "updated_at", "recovered_from")


def _payload_supported_without_repairable_fields(self, payload: dict[str, object]) -> bool:
    """Observation: the payload passes the strict schema check once the fields a
    canonical rewrite restores (name, timestamp, recovery marker) are set aside."""

    remainder = dict(payload)
    for key in _CALLER_REPAIRABLE_FIELDS:
        remainder.pop(key, None)
    return self._is_supported_payload(remainder)


def _payload_blank_project_name_is_recoverable(self, payload: object) -> bool:
    """Return ``True`` when a blank ``project_name`` can be recovered safely."""

    candidate = _unmarked_payload_with_repairable_name(payload, blank_only=True)
    return candidate is not None and _payload_supported_without_repairable_fields(self, candidate)


def _unmarked_payload_with_repairable_name(
    payload: object, *, blank_only: bool = False
) -> dict[str, object] | None:
    candidate = _payload_as_plain_dict(payload)
    if candidate is None or "recovered_from" in candidate:
        return None
    name = candidate.get("project_name")
    if (name is None and not blank_only) or _project_name_is_blank(name):
        return candidate
    return None


def _vault_payload_has_non_plain_json_shapes(value: object) -> bool:
    """Return ``True`` when *value* still contains non-plain JSON container shapes.

    Delegates to the shared :func:`_payload_has_non_plain_json_shapes` so the
    vault classification stays the canonical reference the other stores match.
    """

    return _payload_has_non_plain_json_shapes(value)


def _sync_vault_temp_source_payload(
    self,
    primary_path: Path,
    source_payloads: AbstractMutableMapping[Path, object] | None = None,
    *,
    preserve_equivalent_raw_wrapper: bool = False,
) -> None:
    temp_source_path = getattr(self, _VAULT_TEMP_SOURCE_PATH_ATTR, None)
    if source_payloads is None:
        source_payloads = getattr(self, _VAULT_SOURCE_PAYLOADS_ATTR, None)
    if not isinstance(source_payloads, AbstractMutableMapping):
        return
    temp_source_paths: list[Path] = [temp_source_path] if isinstance(temp_source_path, Path) else []
    state_root = primary_path.parent
    for candidate_path in (
        self._tmp_state_path(state_root),
        self._backup_tmp_state_path(state_root),
        self._seed_tmp_state_path(state_root),
    ):
        if candidate_path not in temp_source_paths and candidate_path in source_payloads:
            temp_source_paths.append(candidate_path)
    if not temp_source_paths:
        return
    try:
        final_primary_payload = json.loads(_read_vault_file_bytes(primary_path).decode("utf-8"))
    except Exception:
        return
    final_primary_payload = _payload_as_plain_dict(final_primary_payload)
    if final_primary_payload is None:
        return
    cleaned_payload = dict(final_primary_payload)
    cleaned_payload.pop("recovered_from", None)
    for candidate_path in temp_source_paths:
        source_payload = source_payloads.get(candidate_path)
        if not isinstance(source_payload, AbstractMapping) or type(source_payload) is dict:
            continue
        _sync_vault_payload_mapping_wrapper(
            source_payload,
            cleaned_payload,
            preserve_equivalent_raw_wrapper=preserve_equivalent_raw_wrapper,
        )


def _sync_vault_source_payloads(
    self,
    primary_path: Path,
    source_payloads: AbstractMutableMapping[Path, object] | None = None,
    *,
    preserve_equivalent_raw_wrapper: bool = False,
) -> None:
    """Reconcile caller-owned vault mapping wrappers with final on-disk payloads."""

    if source_payloads is None:
        source_payloads = getattr(self, _VAULT_SOURCE_PAYLOADS_ATTR, None)
    if not isinstance(source_payloads, AbstractMutableMapping):
        return
    if type(source_payloads) is dict and not source_payloads:
        return
    try:
        primary_payload = json.loads(_read_vault_file_bytes(primary_path).decode("utf-8"))
    except Exception:
        primary_payload = None
    if isinstance(primary_payload, AbstractMapping) and type(primary_payload) is not dict:
        primary_payload = _payload_as_plain_dict(primary_payload)
    if isinstance(primary_payload, dict):
        primary_payload = dict(primary_payload)
        primary_payload.pop("recovered_from", None)
    temp_source_path = getattr(self, _VAULT_TEMP_SOURCE_PATH_ATTR, None)
    for path, source_payload in source_payloads.items():
        if path == temp_source_path:
            # Temp sources are reconciled separately because they may be
            # ephemeral recovery inputs rather than durable on-disk state.
            continue
        if not isinstance(source_payload, AbstractMapping) or type(source_payload) is dict:
            continue
        try:
            final_payload = json.loads(_read_vault_file_bytes(path).decode("utf-8"))
        except Exception:
            if isinstance(primary_payload, dict):
                final_payload = dict(primary_payload)
            else:
                continue
        if isinstance(final_payload, dict):
            _sync_vault_payload_mapping_wrapper(
                source_payload,
                final_payload,
                preserve_equivalent_raw_wrapper=preserve_equivalent_raw_wrapper,
            )
    _sync_vault_temp_source_payload(
        self,
        primary_path,
        source_payloads,
        preserve_equivalent_raw_wrapper=preserve_equivalent_raw_wrapper,
    )


def _vault_temp_source_path(
    self,
    state_root: Path,
    recovered_source: str | None,
) -> Path | None:
    if recovered_source == "tmp":
        return self._tmp_state_path(state_root)
    if recovered_source == "backup_tmp":
        return self._backup_tmp_state_path(state_root)
    if recovered_source == "seed_tmp":
        return self._seed_tmp_state_path(state_root)
    return None


def _payload_updated_at_is_recoverable(self, payload: object) -> bool:
    """Return ``True`` when ``updated_at`` is absent or can be normalized."""

    payload = _payload_as_plain_dict(payload)
    if payload is None:
        return False
    if "updated_at" not in payload or payload.get("updated_at") is None:
        return True
    raw_updated_at = payload.get("updated_at")
    if isinstance(raw_updated_at, str) and not raw_updated_at.strip():
        # Treat blank timestamps like missing metadata so auxiliary vault
        # state can still be recovered or rewritten deterministically.
        return True
    return self._parse_updated_at(raw_updated_at) is not None


def _payload_missing_project_name_is_recoverable(
    self,
    payload: object,
    *,
    allow_blank_name_with_malformed_timestamp: bool = False,
) -> bool:
    """Check whether an unmarked auxiliary payload can have its name repaired.

    A missing name requires a recoverable timestamp. Callers that rewrite the
    timestamp can also keep a blank name paired with a malformed timestamp.
    """

    candidate = _unmarked_payload_with_repairable_name(payload)
    if candidate is None:
        return False
    timestamp_is_replaceable = allow_blank_name_with_malformed_timestamp and candidate.get("project_name") is not None
    if not timestamp_is_replaceable and not _payload_updated_at_is_recoverable(self, candidate):
        return False
    return _payload_supported_without_repairable_fields(self, candidate)


def _payload_missing_project_name_can_preserve_lock_state(self, payload: object) -> bool:
    """Return ``True`` when primary recovery can keep a recoverable lock value.

    Unlike :func:`_payload_missing_project_name_is_recoverable`, a malformed
    ``updated_at`` does not disqualify the payload here: only the lock value is
    kept, and the rewrite replaces the timestamp.
    """

    candidate = _unmarked_payload_with_repairable_name(payload)
    return candidate is not None and _payload_supported_without_repairable_fields(self, candidate)


# Directory metadata helpers. Research content and access credentials belong
# to the encrypted project store; this metadata cannot unlock that store.

import json
import re
from datetime import datetime, timedelta, timezone
UTC = timezone.utc
from dataclasses import dataclass, replace
from pathlib import Path


_STATE_FILE = ".vault_state.json"
_BACKUP_STATE_FILE = ".vault_state.bak.json"
_SEED_STATE_FILE = ".vault_state.seed.json"
_SCHEMA_VERSION = 1
_CANONICAL_DICT_KEYS = {"schema_version", "updated_at", "project_name", "is_locked", "recovered_from"}


@dataclass
class VaultState:
    project_name: str
    root_dir: Path
    is_locked: bool = True

    def __post_init__(self) -> None:
        if isinstance(self.project_name, str):
            self.project_name = _as_plain_str(self.project_name)


class _VaultServiceBase:
    """Inner layer of :class:`VaultService`; never instantiated on its own.

    The public class at the end of this module subclasses this one and names
    every method it overrides in its own body. Where an override delegates to
    the inner step it calls ``_VaultServiceBase.<name>(self, ...)`` explicitly,
    and every ``self.<name>`` call made from here resolves to the public
    override, so the effective writer and recovery path are the ones listed on
    :class:`VaultService`.
    """

    def lock(self, state: VaultState) -> None:
        if state.is_locked:
            return
        self._write_state(VaultState(state.project_name, state.root_dir, is_locked=True), lock_transition=True)
        state.is_locked = True

    def unlock(self, state: VaultState) -> None:
        if not state.is_locked:
            return
        self._write_state(VaultState(state.project_name, state.root_dir, is_locked=False), lock_transition=True)
        state.is_locked = False

    def clear_state(self, state: VaultState) -> None:
        for path in (
            self._state_path(state.root_dir),
            self._backup_state_path(state.root_dir),
            self._seed_state_path(state.root_dir),
            self._tmp_state_path(state.root_dir),
            self._backup_tmp_state_path(state.root_dir),
            self._seed_tmp_state_path(state.root_dir),
            self._corrupt_state_path(state.root_dir),
            self._corrupt_path_for(self._backup_state_path(state.root_dir)),
            self._corrupt_path_for(self._seed_state_path(state.root_dir)),
            self._corrupt_path_for(self._tmp_state_path(state.root_dir)),
            self._corrupt_path_for(self._backup_tmp_state_path(state.root_dir)),
            self._corrupt_path_for(self._seed_tmp_state_path(state.root_dir)),
        ):
            self._unlink_if_exists(path)
        state.is_locked = True

    def _state_path(self, root_dir: Path) -> Path:
        return root_dir / _STATE_FILE

    def _backup_state_path(self, root_dir: Path) -> Path:
        return root_dir / _BACKUP_STATE_FILE

    def _tmp_state_path(self, root_dir: Path) -> Path:
        return self._state_path(root_dir).with_suffix(".tmp")

    def _backup_tmp_state_path(self, root_dir: Path) -> Path:
        return self._backup_state_path(root_dir).with_suffix(".tmp")

    def _seed_state_path(self, root_dir: Path) -> Path:
        return root_dir / _SEED_STATE_FILE

    def _seed_tmp_state_path(self, root_dir: Path) -> Path:
        return self._seed_state_path(root_dir).with_suffix(".tmp")

    def _corrupt_state_path(self, root_dir: Path) -> Path:
        return self._state_path(root_dir).with_suffix(".corrupt.json")

    def _write_state(
        self,
        state: VaultState,
        recovered_from: str | None = None,
        updated_at: str | None = None,
        preserve_primary_corrupt: bool = False,
        preserve_backup_corrupt: bool = False,
        preserve_seed_corrupt: bool = False,
        *,
        lock_transition: bool = False,
    ) -> None:
        state.root_dir.mkdir(parents=True, exist_ok=True)
        write_timestamp = updated_at or datetime.now(UTC).isoformat()
        fresh_lock_transition = lock_transition and updated_at is None
        prior_payload = self._read_backup_source(state.root_dir) if fresh_lock_transition else None
        if prior_payload is not None and self._is_recoverable_state(prior_payload, state.project_name):
            prior_timestamp = self._recovery_payload_updated_at(prior_payload)
            if prior_timestamp is not None and prior_timestamp >= write_timestamp:
                # A fallback seed must outrank the snapshot being rotated even
                # when successive lock writes see equal or decreasing wall time.
                try:
                    write_timestamp = (datetime.fromisoformat(prior_timestamp) + timedelta(microseconds=1)).isoformat()
                except OverflowError as error:
                    raise OSError("vault lock timestamp cannot advance") from error
        payload = {
            "schema_version": _SCHEMA_VERSION,
            "updated_at": write_timestamp,
            "project_name": state.project_name,
            "is_locked": state.is_locked,
        }
        normalized_recovered_from = self._parse_recovered_from(recovered_from)
        if normalized_recovered_from is not None:
            payload["recovered_from"] = normalized_recovered_from
        # Preserve the prior primary if the rewrite fails, then resync backup to the
        # latest valid state once the atomic replace succeeds.
        if not fresh_lock_transition:
            self._write_backup(state.root_dir)
        elif prior_payload is not None:
            self._write_backup_payload(state.root_dir, prior_payload)
        _write_vault_payload(self._state_path(state.root_dir), payload)
        backup_written = self._write_backup_payload(state.root_dir, payload)
        if not backup_written:
            self._write_seed(state.root_dir, self._backup_payload(payload))
        self._clear_recovery_artifacts(
            state.root_dir,
            preserve_seed=not backup_written,
            preserve_primary_corrupt=preserve_primary_corrupt,
            preserve_backup_corrupt=preserve_backup_corrupt,
            preserve_seed_corrupt=preserve_seed_corrupt,
        )

    def _quarantine_invalid_state(self, root_dir: Path) -> None:
        state_path = self._state_path(root_dir)
        if not state_path.exists():
            return
        self._quarantine_path(state_path)

    def _quarantine_invalid_backup(self, root_dir: Path) -> None:
        backup_path = self._backup_state_path(root_dir)
        if not backup_path.exists():
            return
        self._quarantine_path(backup_path)

    def _quarantine_invalid_seed(self, root_dir: Path) -> None:
        seed_path = self._seed_state_path(root_dir)
        if not seed_path.exists():
            return
        self._quarantine_path(seed_path)

    def _quarantine_missing_required_metadata(self, path: Path, payload: object) -> bool:
        if not isinstance(payload, dict):
            return False
        if "project_name" not in payload or "is_locked" not in payload:
            self._quarantine_path(path)
            return True
        if self._parse_project_name(payload.get("project_name")) is None:
            self._quarantine_path(path)
            return True
        if self._parse_is_locked(payload.get("is_locked")) is None:
            self._quarantine_path(path)
            return True
        return False

    def _clear_quarantine_state(
        self,
        root_dir: Path,
        preserve_primary_corrupt: bool = False,
        preserve_backup_corrupt: bool = False,
        preserve_seed_corrupt: bool = False,
    ) -> None:
        if not preserve_primary_corrupt:
            self._unlink_if_exists(self._corrupt_state_path(root_dir))
        if not preserve_backup_corrupt:
            self._unlink_if_exists(self._corrupt_path_for(self._backup_state_path(root_dir)))
        if not preserve_seed_corrupt:
            self._unlink_if_exists(self._corrupt_path_for(self._seed_state_path(root_dir)))
        self._unlink_if_exists(self._corrupt_path_for(self._tmp_state_path(root_dir)))
        self._unlink_if_exists(self._corrupt_path_for(self._backup_tmp_state_path(root_dir)))
        self._unlink_if_exists(self._corrupt_path_for(self._seed_tmp_state_path(root_dir)))

    def _clear_temporary_state(self, root_dir: Path) -> None:
        self._unlink_if_exists(self._tmp_state_path(root_dir))
        self._unlink_if_exists(self._backup_tmp_state_path(root_dir))
        self._unlink_if_exists(self._seed_tmp_state_path(root_dir))

    def _clear_seed_state(self, root_dir: Path) -> None:
        self._unlink_if_exists(self._seed_state_path(root_dir))

    def _finish_retained_primary_read(
        self,
        root_dir: Path,
        backup_payload: dict[str, object] | None,
        seed_payload: dict[str, object] | None,
        *,
        backup_present: bool,
        seed_present: bool,
    ) -> tuple[bool, bool]:
        """Quarantine stale auxiliaries before cleanup and leave seed disposition to the caller."""
        preserve_backup_corrupt = backup_present and backup_payload is None
        preserve_seed_corrupt = seed_present and seed_payload is None
        if self._needs_audit_quarantine(backup_payload):
            self._quarantine_invalid_backup(root_dir)
            preserve_backup_corrupt = True
        if self._needs_audit_quarantine(seed_payload):
            self._quarantine_invalid_seed(root_dir)
            preserve_seed_corrupt = True
        self._clear_recovery_artifacts(
            root_dir,
            preserve_seed=True,
            preserve_backup_corrupt=preserve_backup_corrupt,
            preserve_seed_corrupt=preserve_seed_corrupt,
        )
        return preserve_backup_corrupt, preserve_seed_corrupt

    def _clear_recovery_artifacts(
        self,
        root_dir: Path,
        *,
        preserve_seed: bool = False,
        preserve_primary_corrupt: bool = False,
        preserve_backup_corrupt: bool = False,
        preserve_seed_corrupt: bool = False,
    ) -> None:
        self._clear_quarantine_state(
            root_dir,
            preserve_primary_corrupt=preserve_primary_corrupt,
            preserve_backup_corrupt=preserve_backup_corrupt,
            preserve_seed_corrupt=preserve_seed_corrupt,
        )
        self._clear_temporary_state(root_dir)
        if not preserve_seed:
            self._clear_seed_state(root_dir)

    def _corrupt_path_for(self, path: Path) -> Path:
        if path.name.endswith(".tmp"):
            return path.with_name(f"{path.name}.corrupt.json")
        if path.name.endswith(".json"):
            return path.with_name(path.name[:-5] + ".corrupt.json")
        return path.with_name(f"{path.name}.corrupt")

    def _load_payload(self, path: Path) -> dict[str, object] | None:
        if not path.exists():
            return None
        try:
            payload = json.loads(_read_vault_file_bytes(path).decode("utf-8"))
        except (json.JSONDecodeError, OSError):
            if path.name == _STATE_FILE:
                self._quarantine_invalid_state(path.parent)
            elif path.suffix == ".tmp":
                self._quarantine_path(path)
            elif path == self._backup_state_path(path.parent):
                self._quarantine_invalid_backup(path.parent)
            elif path == self._seed_state_path(path.parent):
                self._quarantine_invalid_seed(path.parent)
            return None
        if not self._is_loadable_payload(payload):
            if path.name == _STATE_FILE:
                self._quarantine_invalid_state(path.parent)
            elif path.suffix == ".tmp":
                self._quarantine_path(path)
            elif path == self._backup_state_path(path.parent):
                self._quarantine_invalid_backup(path.parent)
            elif path == self._seed_state_path(path.parent):
                self._quarantine_invalid_seed(path.parent)
            return None
        return payload

    def _read_backup_source(self, root_dir: Path) -> dict[str, object] | None:
        state_path = self._state_path(root_dir)
        if not state_path.exists():
            return None
        return self._read_supported_payload(state_path)

    def _write_backup(self, root_dir: Path) -> bool:
        payload = self._read_backup_source(root_dir)
        if payload is None:
            return False
        return self._write_backup_payload(root_dir, payload)

    def _write_backup_payload(self, root_dir: Path, payload: dict[str, object]) -> bool:
        backup_path = self._backup_state_path(root_dir)
        canonical_payload = self._backup_payload(payload)
        try:
            _write_vault_payload(backup_path, canonical_payload)
        except OSError:
            return False
        return True

    def _write_seed(self, root_dir: Path, payload: dict[str, object]) -> bool:
        seed_path = self._seed_state_path(root_dir)
        try:
            _write_vault_payload(seed_path, payload)
        except OSError:
            return False
        return True

    def _backup_payload(self, payload: dict[str, object]) -> dict[str, object]:
        backup_payload: dict[str, object] = {
            "schema_version": self._parse_schema_version(payload) or _SCHEMA_VERSION,
            "project_name": self._parse_project_name(payload.get("project_name")) or "",
            "is_locked": self._parse_is_locked(payload.get("is_locked")) is True,
        }
        normalized_updated_at = self._parse_updated_at(payload.get("updated_at"))
        if normalized_updated_at is not None:
            backup_payload["updated_at"] = normalized_updated_at
        return backup_payload

    def _read_supported_payload(self, path: Path) -> dict[str, object] | None:
        try:
            payload = json.loads(_read_vault_file_bytes(path).decode("utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        if not isinstance(payload, dict) or not self._is_supported_payload(payload):
            return None
        return payload

    def _is_loadable_payload(self, payload: object) -> bool:
        # Optional metadata can be malformed while the persisted lock state remains recoverable.
        # In particular, an invalid stored project_name must still load so create_or_open()
        # can force the vault back into a safe locked state before rewriting canonical metadata.
        if not isinstance(payload, dict):
            return False
        return True

    def _is_supported_payload(self, payload: object) -> bool:
        # Backup rotation stays strict so rewritten state drops malformed metadata fields.
        if not self._is_loadable_payload(payload):
            return False
        if "is_locked" in payload and self._parse_is_locked(payload.get("is_locked")) is None:
            return False
        if self._parse_schema_version(payload) is None:
            return False
        if isinstance(payload, dict) and self._has_unknown_fields(payload):
            return False
        if "project_name" in payload and self._parse_project_name(payload.get("project_name")) is None:
            return False
        if "recovered_from" in payload and self._parse_recovered_from(payload.get("recovered_from")) is None:
            return False
        if "updated_at" in payload and self._parse_updated_at(payload.get("updated_at")) is None:
            return False
        return True

    def _primary_state_needs_recovery(self, payload: dict[str, object], expected_project_name: str) -> bool:
        if "project_name" not in payload or "is_locked" not in payload:
            return True
        project_name = self._parse_project_name(payload.get("project_name"))
        if project_name is None or project_name != expected_project_name:
            return True
        return self._parse_is_locked(payload.get("is_locked")) is None

    def _is_recoverable_state(self, payload: object, expected_project_name: str) -> bool:
        if not isinstance(payload, dict):
            return False
        project_name = self._parse_project_name(payload.get("project_name"))
        if project_name is None or project_name != expected_project_name:
            return False
        return self._parse_is_locked(payload.get("is_locked")) is not None

    def _recovery_payload_updated_at(self, payload: dict[str, object]) -> str | None:
        return self._parse_updated_at(payload.get("updated_at"))

    def _unlink_if_exists(self, path: Path) -> bool:
        """Best-effort removal of a stale vault artifact or marker.

        Returns ``True`` when nothing is left at *path* (removed or already
        absent) and ``False`` when the unlink was refused. A refusal is never
        raised or retried; while a hardened entry point is tracking its
        best-effort effects the path is also recorded as uncleared.
        """

        try:
            path.unlink(missing_ok=True)
        except OSError:
            _note_vault_best_effort_shortfall(self, uncleared=(path,))
            return False
        return True

    def _parse_is_locked(self, value: object) -> bool | None:
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            if value in {0, 1}:
                return bool(value)
            return None
        if isinstance(value, str):
            normalized = value.strip().lower()
            if not normalized:
                return None
            if normalized in {"true", "1", "yes", "on"}:
                return True
            if normalized in {"false", "0", "no", "off"}:
                return False
            return None
        return None

    def _parse_schema_version(self, payload: dict[str, object]) -> int | None:
        if "schema_version" not in payload:
            return 0
        value = payload.get("schema_version")
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        if value < 0 or value > _SCHEMA_VERSION:
            return None
        return value

    def _parse_recovered_from(self, value: object) -> str | None:
        if not isinstance(value, str):
            return None
        normalized = re.sub(r"[-\s]+", "_", value.strip().lower())
        if normalized in {"tmp", "backup", "seed"}:
            return normalized
        if normalized == "backup_tmp":
            return "backup"
        if normalized == "seed_tmp":
            return "seed"
        return None

    def _recovery_marker(self, *, primary_unavailable: bool, recovered_source: str | None) -> str | None:
        if not primary_unavailable:
            return None
        return self._parse_recovered_from(recovered_source)

    def _has_unknown_fields(self, payload: dict[str, object]) -> bool:
        return any(key not in _CANONICAL_DICT_KEYS for key in payload)

__all__ = ["VaultBestEffortOutcome", "VaultService", "VaultState", "validate_project_name"]

_VAULT_SOURCE_PAYLOADS_ATTR = "_vault_source_payloads"
_VAULT_TEMP_SOURCE_PATH_ATTR = "_vault_temp_source_path"
_VAULT_SALVAGED_AUX_SOURCE_ATTR = "_vault_salvaged_aux_source"

# Filesystem outcome conventions for the vault helpers below. They are kept
# deliberately distinct rather than forced through one abstraction:
#
# * Descriptor reads (``_read_vault_file_bytes``) open without following
#   symlinks, admit only regular files and raise ``OSError`` otherwise; the
#   caller owns the decision to quarantine, skip or fall back. The backup
#   metadata peek in ``create_or_open`` is the single deliberate
#   ``allow_symlink=True`` read and stays separate from normal reads.
# * Authoritative publication (``_staged_vault_write`` and its two writers)
#   either completes the atomic replace or raises after removing its own staged
#   temp, so a returned call means the target now holds the new bytes.
# * Quarantine moves (``_quarantine_path`` and the service's
#   ``_quarantine_path``, both through ``_quarantine_corrupt_artifact``) belong
#   with publication: they move the artifact aside or raise, so they return
#   nothing and a returned call means the live path no longer holds it.
# * Forensic restoration and cleanup are best-effort: they never raise
#   ``OSError`` to the caller and never retry. They report what they could not
#   do instead -- the restore helpers (the shared corrupt-artifact loop behind
#   ``_restore_existing_corrupt_artifacts`` and the two auxiliary restores)
#   return the paths left unrestored, ``_remove_vault_temp_path`` and the
#   service's ``_unlink_if_exists`` return whether the path is gone -- so a
#   completed load or save is not mistaken for proof that every forensic
#   effect landed.
#
# ``create_or_open``, ``_write_state`` and ``clear_state`` gather those reports
# into ``VaultService.last_best_effort_outcome``. A nested save inside a load
# adds to the load's record rather than replacing it. The record lives only on
# the service instance: it is never written to disk, never retried from and
# never turns a completed call into a failure. Temp cleanup inside a failed staged
# write is the one report not gathered, because that write re-raises its
# original ``OSError``, which stays the authoritative outcome.
_UnrestoredPaths = tuple[Path, ...]
_VAULT_BEST_EFFORT_SHORTFALL_ATTR = "_vault_best_effort_shortfall"


@dataclass(frozen=True)
class VaultBestEffortOutcome:
    """What the best-effort steps of the latest vault load, save or clear left undone.

    ``unrestored`` names forensic artifacts (corrupt-artifact snapshots and
    auxiliary snapshots) that could not be put back; ``uncleared`` names stale
    artifacts or markers whose removal was refused. Both are in the order the
    steps ran, without duplicates. The record is diagnostic only: an empty one
    means every best-effort step reported success, and a non-empty one never
    changes what the call returned or raised.
    """

    unrestored: tuple[Path, ...] = ()
    uncleared: tuple[Path, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.unrestored and not self.uncleared


class _VaultBestEffortShortfall:
    """Mutable collector for one outermost hardened vault call."""

    def __init__(self) -> None:
        self.unrestored: list[Path] = []
        self.uncleared: list[Path] = []


def _note_vault_best_effort_shortfall(
    self,
    *,
    unrestored: tuple[Path, ...] = (),
    uncleared: tuple[Path, ...] = (),
) -> None:
    """Record best-effort shortfalls on the active collector, if one is open.

    Outside a hardened ``create_or_open``/``_write_state``/``clear_state`` call
    there is no collector and the report is dropped, matching the helpers' own
    contract that a refusal never raises.
    """

    collector = getattr(self, _VAULT_BEST_EFFORT_SHORTFALL_ATTR, None)
    if not isinstance(collector, _VaultBestEffortShortfall):
        return
    for target, paths in ((collector.unrestored, unrestored), (collector.uncleared, uncleared)):
        for path in paths:
            if path not in target:
                target.append(path)


def _reports_vault_best_effort_outcome(func):
    """Gather the best-effort reports of a hardened vault entry point.

    The outermost call opens the collector and, however it exits, publishes the
    frozen :class:`VaultBestEffortOutcome` and removes the collector, so a
    raised error never leaves a stale collector that would make the next call
    look nested. A nested call adds to the open collector.
    """

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        if isinstance(getattr(self, _VAULT_BEST_EFFORT_SHORTFALL_ATTR, None), _VaultBestEffortShortfall):
            return func(self, *args, **kwargs)
        collector = _VaultBestEffortShortfall()
        setattr(self, _VAULT_BEST_EFFORT_SHORTFALL_ATTR, collector)
        try:
            return func(self, *args, **kwargs)
        finally:
            try:
                delattr(self, _VAULT_BEST_EFFORT_SHORTFALL_ATTR)
            except AttributeError:
                pass
            self.last_best_effort_outcome = VaultBestEffortOutcome(
                unrestored=tuple(collector.unrestored),
                uncleared=tuple(collector.uncleared),
            )

    return wrapper


def _quarantine_path_impl(path: Path, corrupt_path: Path) -> None:
    _quarantine_corrupt_artifact(path, corrupt_path)


def _quarantine_path(path: Path) -> None:
    _quarantine_path_impl(path, path.with_suffix(".corrupt.json"))


def _vault_corrupt_path_for(path: Path) -> Path:
    # Route through the shared corrupt-path namer rather than a vault-local copy
    # of the same three-case suffix logic, so a blocking alias quarantines under
    # the identical name whether the vault or a sibling store handles it.
    return _corrupt_artifact_path_for(path)


def _quarantine_blocking_vault_artifact(path: Path) -> None:
    # The blocking-alias guard is store-agnostic now that the corrupt-path namer
    # is shared; delegate to the shared helper and keep this thin wrapper as the
    # vault's named entry point.
    _quarantine_blocking_corrupt_artifact(path)


def _quarantine_blocking_vault_directory(path: Path) -> bool:
    if path.is_symlink():
        return False
    if path.exists() and not path.is_dir():
        _quarantine_corrupt_artifact(path, _vault_corrupt_path_for(path))
        return True
    return False


def _remove_vault_temp_path(path: Path) -> bool:
    """Best-effort removal of a staged vault temp.

    Returns ``True`` when nothing is left at *path* afterwards (removed,
    quarantined out of the way, or already absent) and ``False`` when the
    cleanup was refused, so callers can tell a completed cleanup from a
    suppressed one without the failure masking the error they are re-raising.
    """

    try:
        if path.is_symlink():
            _quarantine_corrupt_artifact(path, path.with_suffix(".corrupt"))
        elif path.exists() and not path.is_file():
            _quarantine_blocking_vault_artifact(path)
        else:
            path.unlink(missing_ok=True)
    except (OSError, RuntimeError):
        # Best-effort cleanup of an interrupted vault temp write. The atomic
        # write paths call this from their ``except OSError: ...; raise`` rollback
        # (``_write_vault_payload``/``_write_vault_bytes``); a constrained runtime
        # can surface a filesystem rejection as ``RuntimeError`` rather than
        # ``OSError``, and letting that escape the rollback would mask the real
        # ``OSError`` being re-raised. Swallow both, matching
        # :func:`_corrupt_artifacts._remove_path`, and report the refusal.
        return False
    return True


def _quarantine_stale_vault_temp_path(path: Path) -> None:
    """Preserve interrupted vault temp writes before staging a fresh write.

    A *zero-byte* leftover carries no forensic content worth preserving: it is
    either the in-progress ``.tmp`` sentinel ``_write_vault_payload`` touches
    (``sentinel.touch()``) or a uuid temp torn open before its first content
    flush. The rollback now cleans the sentinel symmetrically, but a crash in the
    success path between ``tmp.replace(path)`` and ``sentinel.unlink`` -- or any
    other interrupted write -- can still strand an empty marker. Preserving such a
    marker as a ``.corrupt`` artifact manufactures bogus malformed state that
    masquerades as a real corrupt payload on the next load, exactly the
    defensive-repair noise this storage floor exists to remove. Drop empty
    leftovers; preserve only temps that actually hold (possibly torn) content.
    """

    try:
        if path.is_symlink():
            _quarantine_corrupt_artifact(path, _vault_corrupt_path_for(path))
        elif path.is_file() and path.stat().st_size == 0:
            path.unlink(missing_ok=True)
        elif path.exists():
            _quarantine_corrupt_artifact(path, _vault_corrupt_path_for(path))
    except (OSError, RuntimeError):
        # Preserving a stale temp before staging a fresh write is best-effort; a
        # constrained runtime can raise ``RuntimeError`` instead of ``OSError`` for
        # the same filesystem rejection, and crashing here would force the engine
        # workflow loop into the defensive one-off repair this floor exists to remove.
        return


def _stale_vault_temp_paths(path: Path) -> tuple[Path, ...]:
    parent = path.parent
    legacy_temp_path = path.with_suffix(".tmp")
    try:
        if not parent.exists():
            return (legacy_temp_path,)
        candidates = sorted(parent.iterdir(), key=lambda item: item.name)
    except OSError:
        return (legacy_temp_path,)
    generated_prefixes = [f".{path.name}."]
    if path.name.startswith("."):
        generated_prefixes.append(f"{path.name}.")
    path_stem = path.name.removesuffix(".json")
    stem_prefix = f"{path_stem}." if path_stem.startswith(".") else f".{path_stem}."
    if stem_prefix not in generated_prefixes:
        generated_prefixes.append(stem_prefix)
    stale_paths = [legacy_temp_path]
    stale_paths.extend(
        candidate
        for candidate in candidates
        if candidate.name.endswith(".tmp") and any(candidate.name.startswith(prefix) for prefix in generated_prefixes)
    )
    return tuple(dict.fromkeys(stale_paths))


def _vault_write_temp_path(path: Path) -> Path:
    # Named seam the vault payload/bytes writers stage through; the body is the
    # shared :func:`_corrupt_artifacts.staged_write_temp_path` so the staged-write
    # temp shape stays one definition across the document and vault stores.
    return _staged_write_temp_path(path)


def _quarantine_stale_vault_temp_paths(path: Path) -> None:
    for temp_path in _stale_vault_temp_paths(path):
        _quarantine_stale_vault_temp_path(temp_path)


def _reject_raced_symlink_vault_temps(path: Path) -> None:
    """Raise FileExistsError if a symlink appeared at any stale temp path after quarantine."""
    for stale in _stale_vault_temp_paths(path):
        if stale.is_symlink():
            _quarantine_corrupt_artifact(stale, stale.with_suffix(".corrupt"))
            _fsync_vault_parent(stale)
            raise FileExistsError(f"vault temp path is a symlink after quarantine: {stale}")


def _fsync_vault_path(path: Path) -> None:
    # Named content-flush seam hardening tests patch in isolation; the body is
    # the shared :func:`_corrupt_artifacts.fsync_file_path` so the durability
    # flush stays one audited path across all stores.
    _fsync_file_path(path)


def _fsync_vault_parent(path: Path) -> None:
    # Named best-effort parent-fsync seam hardening tests patch in isolation; the
    # body is the shared :func:`_corrupt_artifacts.fsync_parent_path` so the
    # directory flush stays one audited path across all stores.
    _fsync_parent_path(path)


def _private_vault_file_opener(path: str, flags: int) -> int:
    # Forensic restores may carry private opaque bytes, not just vault metadata.
    return os.open(path, flags, 0o600)


def _staged_vault_write(
    path: Path,
    content: str | bytes,
    *,
    encoding: str | None,
    use_sentinel: bool,
) -> None:
    """Stage *content* through the vault store's atomic-write body.

    The canonical payload write (``_write_vault_payload``) and the verbatim
    forensic-snapshot byte restore (``_write_vault_bytes``) carried byte-for-byte
    identical write loops apart from text-vs-binary staging and the in-progress
    ``.tmp`` sentinel: mkdir the parent, reject a parent that resolves through a
    symlink alias, quarantine any blocking target artifact and any stale temp,
    reject a stale temp that raced into a symlink, stage the write under the
    hidden ``.{name}.{uuid}.tmp`` sibling, flush its content through the
    ``_fsync_vault_path`` durability seam, reject a temp that itself raced into a
    symlink, atomically ``replace`` it into place, then best-effort flush the
    parent -- cleaning the staged temp on any ``OSError`` so a torn write never
    strands a half-written sibling for the next stale-temp sweep to preserve as
    masquerading-corrupt noise.

    The vault writers stay vault-local rather than delegating to the shared
    :func:`_corrupt_artifacts.staged_atomic_write` (which the basket and
    context-set stores share) because vault adds the parent symlink-alias guard,
    the pre- and post-stage ``_reject_raced_symlink_vault_temps`` checks, and the
    in-progress ``.tmp`` sentinel that body does not model. Both writers still
    call the named per-store seams (quarantine, fsync, temp removal) by name, so
    the flush-seam and symlink-hardening tests keep patching the module globals
    and exercising the shared loop unchanged.

    Text payloads pass ``encoding="utf-8"`` (staging in ``"x"`` text mode);
    verbatim byte restores pass ``encoding=None`` (binary ``"xb"``) so the
    quarantined bytes republish without re-encoding. ``use_sentinel`` touches and
    cleans the visible ``{stem}.tmp`` in-progress marker only on the canonical
    payload path.
    """

    tmp = _vault_write_temp_path(path)
    mode = "x" if encoding is not None else "xb"
    sentinel = path.with_suffix(".tmp") if use_sentinel else None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if _path_uses_symlink_alias(path.parent):
            raise ValueError(f"vault state parent uses a symlink alias: {path.parent!r}")
        _quarantine_blocking_vault_artifact(path)
        _quarantine_stale_vault_temp_paths(path)
        _reject_raced_symlink_vault_temps(path)
        if sentinel is not None:
            sentinel.touch()
        with open(tmp, mode, encoding=encoding, opener=_private_vault_file_opener) as file:
            file.write(content)
            file.flush()
        _fsync_vault_path(tmp)
        if tmp.is_symlink():
            raise FileExistsError(f"vault temp path became a symlink: {tmp}")
        _reject_raced_symlink_vault_temps(path)
        tmp.replace(path)
        if sentinel is not None:
            sentinel.unlink(missing_ok=True)
        _fsync_vault_parent(path)
    except OSError:
        _remove_vault_temp_path(tmp)
        # Symmetric with the success-path ``sentinel.unlink`` above: a torn write
        # that touched the in-progress ``.tmp`` sentinel but never reached the
        # atomic replace must not leave that empty marker behind. Otherwise the
        # next write's ``_quarantine_stale_vault_temp_paths`` sweep preserves the
        # zero-byte sentinel as a ``.corrupt`` forensic artifact -- the
        # masquerading-corrupt noise this storage floor exists to remove. Clean
        # it best-effort so the original ``OSError`` still surfaces unmasked.
        if sentinel is not None:
            try:
                sentinel.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _write_vault_payload(path: Path, payload: object) -> None:
    _staged_vault_write(
        path,
        _canonical_json_dumps(payload),
        encoding="utf-8",
        use_sentinel=True,
    )


def _payload_is_canonical_vault_snapshot(payload: object, state) -> bool:
    """Return ``True`` when ``payload`` is already a clean canonical mirror of ``state``.

    A canonical snapshot carries only the four expected fields with the project
    name and lock state matching ``state`` and no stale ``recovered_from`` marker
    or unknown keys. Used to skip rewriting a backup that already reflects the
    healthy vault state.
    """

    if not isinstance(payload, AbstractMapping):
        return False
    if set(payload.keys()) - {"schema_version", "updated_at", "project_name", "is_locked"}:
        return False
    return (
        payload.get("project_name") == state.project_name
        and payload.get("is_locked") is state.is_locked
        and payload.get("schema_version") == 1
    )


def _write_vault_bytes(path: Path, data: bytes) -> None:
    """Write raw vault artifact bytes atomically and flush the containing directory."""

    _staged_vault_write(path, data, encoding=None, use_sentinel=False)


def _auxiliary_state_paths(self, state_root: Path) -> tuple[Path, ...]:
    """Return the auxiliary vault state files for *state_root*."""

    return (
        self._backup_state_path(state_root),
        self._seed_state_path(state_root),
        self._tmp_state_path(state_root),
        self._backup_tmp_state_path(state_root),
        self._seed_tmp_state_path(state_root),
    )


def _parse_updated_at(self, raw_updated_at: object) -> str | None:
    # Delegate to the shared recovery parser (strip, fold trailing ``z``, parse,
    # normalize to canonical +00:00) so a given on-disk ``updated_at`` recovers to
    # the same instant regardless of which store reads it. This reader's previous
    # strip/fold-then-``_original`` body was byte-identical to the shared parser
    # across the recoverable and rejected inputs the parity test pins.
    return parse_recovered_timestamp(raw_updated_at)


def _quarantine_missing_required_metadata(self, path: Path, payload: object) -> bool:
    original_payload = payload
    payload = _payload_as_plain_dict(payload)
    if payload is None:
        if isinstance(original_payload, AbstractMapping):
            self._quarantine_path(path)
            return True
        return False
    state_root = path.parent
    auxiliary_paths = self._auxiliary_state_paths(state_root)
    if path in auxiliary_paths and _payload_project_name_is_missing_or_blank(payload):
        if isinstance(original_payload, AbstractMapping) and type(original_payload) is not dict:
            _sync_recoverable_vault_payload_mapping_wrapper(original_payload, payload)
        # Auxiliary vault files can be repaired using the project name the
        # caller already supplied, but only when the rest of the payload is
        # still recoverable. Blank names are recoverable even when the
        # timestamp is malformed because the caller can rewrite the payload
        # deterministically; truly missing names still need a recoverable
        # timestamp to avoid accepting opaque auxiliary state.
        if _payload_missing_project_name_is_recoverable(
            self, payload, allow_blank_name_with_malformed_timestamp=True
        ):
            return False
        if isinstance(original_payload, AbstractMapping) and type(original_payload) is not dict:
            _sync_vault_payload_mapping_wrapper(
                original_payload,
                _safe_json_value({key: value for key, value in payload.items() if key != "recovered_from"}),
            )
        self._quarantine_path(path)
        return True
    if isinstance(original_payload, AbstractMapping) and type(original_payload) is not dict:
        _sync_vault_payload_mapping_wrapper(
            original_payload,
            _safe_json_value({key: value for key, value in payload.items() if key != "recovered_from"}),
        )
    return _VaultServiceBase._quarantine_missing_required_metadata(self, path, payload)


def _snapshot_existing_corrupt_artifacts(
    self,
    state_root: Path,
) -> tuple[tuple[Path, bool, bytes | None], ...]:
    snapshots: list[tuple[Path, bool, bytes | None]] = []
    for live_path, corrupt_path in (
        (self._state_path(state_root), self._corrupt_state_path(state_root)),
        (self._backup_state_path(state_root), self._corrupt_path_for(self._backup_state_path(state_root))),
        (self._seed_state_path(state_root), self._corrupt_path_for(self._seed_state_path(state_root))),
        (self._tmp_state_path(state_root), self._corrupt_path_for(self._tmp_state_path(state_root))),
        (self._backup_tmp_state_path(state_root), self._corrupt_path_for(self._backup_tmp_state_path(state_root))),
        (self._seed_tmp_state_path(state_root), self._corrupt_path_for(self._seed_tmp_state_path(state_root))),
    ):
        if not corrupt_path.exists():
            continue
        snapshots.append((corrupt_path, live_path.exists(), _snapshot_corrupt_artifact_bytes(corrupt_path)))
    return tuple(snapshots)


def _restore_existing_corrupt_artifacts(
    self,
    snapshots: tuple[tuple[Path, bool, bytes | None], ...],
) -> _UnrestoredPaths:
    # Plain byte payloads flow through ``_write_vault_bytes`` so the restore
    # writer shares the ``_fsync_vault_path`` content-flush seam used by
    # canonical vault state. A raw ``write_bytes`` here was once the lone restore
    # writer on this floor that skipped that seam: a torn restore during recovery
    # rollback would republish a half-written forensic artifact that itself
    # masquerades as corrupt, defeating the snapshot's audit purpose. The
    # restore loop is the canonical one shared by the basket and context-set
    # stores; restore stays best-effort, so a rejected flush is swallowed and
    # the corrupt path is returned as unrestored instead.
    return _restore_corrupt_artifact_snapshots(snapshots, _write_vault_bytes)


def _recovery_marker_missing_updated_at_is_clean(self, payload: object, expected_project_name: str) -> bool:
    """Return ``True`` when an auxiliary vault payload can be recovered without ``updated_at``."""

    payload = _payload_as_plain_dict(payload)
    if payload is None:
        return False
    if "updated_at" in payload or "recovered_from" in payload:
        return False
    if not self._is_supported_payload(payload):
        return False
    return self._is_recoverable_state(payload, expected_project_name)


def _snapshot_dirty_auxiliary_artifacts(
    self,
    state_root: Path,
    expected_project_name: str,
) -> tuple[tuple[Path, bytes], ...]:
    snapshots: list[tuple[Path, bytes]] = []
    for live_path in self._auxiliary_state_paths(state_root):
        corrupt_path = self._corrupt_path_for(live_path)
        if live_path.is_symlink():
            continue
        if live_path.is_dir():
            snapshot = _snapshot_corrupt_artifact_bytes(live_path)
            if snapshot is not None:
                snapshots.append((corrupt_path, snapshot))
            continue
        if not live_path.exists():
            continue
        try:
            raw_bytes = _read_vault_file_bytes(live_path)
        except OSError:
            continue
        try:
            payload = json.loads(raw_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError):
            # Unparseable auxiliary bytes are a current corruption signal. Preserve
            # them as a quarantine artifact for audit instead of letting temp
            # cleanup silently drop them, mirroring the durable-state quarantine.
            snapshots.append((corrupt_path, raw_bytes))
            continue
        if isinstance(payload, dict) and "recovered_from" in payload:
            snapshots.append((corrupt_path, raw_bytes))
            continue
        if _recovery_marker_missing_updated_at_is_clean(self, payload, expected_project_name):
            continue
        if not self._needs_audit_quarantine(payload):
            continue
        snapshots.append((corrupt_path, raw_bytes))
    return tuple(snapshots)


def _restore_dirty_auxiliary_artifacts(self, snapshots: tuple[tuple[Path, bytes], ...]) -> _UnrestoredPaths:
    """Best-effort re-publication of dirty auxiliary quarantine snapshots.

    Returns the corrupt paths whose snapshot could not be restored: a write
    refused with ``OSError``, or a directory snapshot that failed to rehydrate
    and was replaced by an empty placeholder directory. An existing directory
    already standing for a directory snapshot counts as preserved.
    """

    unrestored: list[Path] = []
    for corrupt_path, data in snapshots:
        if corrupt_path.exists():
            if _is_directory_snapshot_bytes(data):
                if corrupt_path.is_file():
                    try:
                        corrupt_path.unlink()
                    except OSError:
                        pass
                elif corrupt_path.is_dir():
                    continue
            else:
                if corrupt_path.is_dir():
                    try:
                        shutil.rmtree(corrupt_path)
                    except OSError:
                        pass
                elif corrupt_path.is_symlink() and corrupt_path.is_file():
                    try:
                        corrupt_path.unlink()
                    except OSError:
                        pass
        try:
            # Ensure the directory tree exists before attempting to write or
            # restore a snapshot.  This also guarantees that any nested
            # directories created by ``_restore_corrupt_artifact_bytes`` will
            # be placed correctly.
            corrupt_path.parent.mkdir(parents=True, exist_ok=True)

            if _is_directory_snapshot_bytes(data):
                # Attempt to restore a directory snapshot.  The helper returns
                # ``True`` on success; otherwise we fall back to creating an
                # empty directory so that the engine can continue operating.
                if _restore_corrupt_artifact_bytes(corrupt_path, data):
                    continue
                # If restoration failed (malformed snapshot), still create a
                # placeholder directory to avoid leaving the file missing.
                # The placeholder carries none of the snapshot content, so
                # the artifact is reported as unrestored.
                unrestored.append(corrupt_path)
                corrupt_path.mkdir(parents=True, exist_ok=True)
                continue

            # Atomically replace any existing regular forensic file so a
            # failed content flush leaves the prior copy intact.
            _write_vault_bytes(corrupt_path, data)
        except OSError:
            # Report the failed refresh without interrupting recovery.
            if corrupt_path not in unrestored:
                unrestored.append(corrupt_path)
    return tuple(unrestored)


def _snapshot_clean_auxiliary_artifacts(
    self,
    state_root: Path,
    expected_project_name: str,
) -> tuple[tuple[Path, bytes], ...]:
    snapshots: list[tuple[Path, bytes]] = []
    for live_path in self._auxiliary_state_paths(state_root):
        if live_path.is_symlink():
            continue
        if not live_path.exists():
            continue
        try:
            raw_bytes = _read_vault_file_bytes(live_path)
            payload = json.loads(raw_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError, OSError):
            continue
        if _recovery_marker_candidate_payload_is_clean(self, payload, expected_project_name):
            snapshots.append((live_path, raw_bytes))
            continue
        if _recovery_marker_candidate_missing_project_name_is_clean(self, payload, expected_project_name):
            snapshots.append((live_path, raw_bytes))
            continue
        if not self._needs_audit_quarantine(payload):
            continue
        snapshots.append((live_path, raw_bytes))
    return tuple(snapshots)


def _restore_clean_auxiliary_artifacts(self, snapshots: tuple[tuple[Path, bytes], ...]) -> _UnrestoredPaths:
    """Best-effort re-publication of clean auxiliary snapshots.

    Returns the live paths whose original bytes could not be written back.
    """

    unrestored: list[Path] = []
    for live_path, data in snapshots:
        try:
            live_path.parent.mkdir(parents=True, exist_ok=True)
            _quarantine_blocking_vault_artifact(live_path)
            # Preserve the original auxiliary bytes so recoverable audit state
            # stays visible instead of being canonicalized away.
            _write_vault_bytes(live_path, data)
        except OSError:
            unrestored.append(live_path)
    return tuple(unrestored)


def _preserve_existing_corrupt_artifacts(
    self,
    state_root: Path,
    preserve_primary_corrupt: bool = False,
    preserve_backup_corrupt: bool = False,
    preserve_seed_corrupt: bool = False,
) -> tuple[bool, bool, bool]:
    # Keep previously quarantined persistent state visible across later writes.
    preserve_primary_corrupt = preserve_primary_corrupt or self._corrupt_state_path(state_root).exists()
    preserve_backup_corrupt = preserve_backup_corrupt or self._corrupt_path_for(self._backup_state_path(state_root)).exists()
    preserve_seed_corrupt = preserve_seed_corrupt or self._corrupt_path_for(self._seed_state_path(state_root)).exists()
    return preserve_primary_corrupt, preserve_backup_corrupt, preserve_seed_corrupt


def _clean_recovery_marker_timestamp(self, payload: object, expected_project_name: str) -> str | None:
    payload = _payload_as_plain_dict(payload)
    if payload is None or "updated_at" not in payload:
        return None
    # The current payload may still carry recovered_from while the rewrite is
    # cleaning up otherwise canonical state. Strip that marker only for the
    # support check so a stable timestamp can survive the rewrite. Check the
    # project identity and timestamp separately to reuse their parsed values.
    fields_to_check = dict(payload)
    project_name = fields_to_check.pop("project_name", None)
    fields_to_check.pop("recovered_from", None)
    raw_timestamp = fields_to_check.pop("updated_at")
    if project_name is None:
        fields_to_check["project_name"] = expected_project_name
    if not self._is_supported_payload(fields_to_check):
        return None
    if project_name is not None:
        project_name = self._parse_project_name(project_name)
        if project_name is None or project_name != expected_project_name:
            return None
    return self._parse_updated_at(raw_timestamp)


def _recovery_marker_candidate_payload_is_clean(self, payload: object, expected_project_name: str) -> bool:
    payload = _payload_as_plain_dict(payload)
    if payload is None:
        return False
    return (
        _clean_recovery_marker_timestamp(self, payload, expected_project_name) is not None
        and "recovered_from" not in payload
    )


def _seed_covers_older_backup(self, primary: object, backup: object, seed: object, project_name: str) -> bool:
    """Keep a current write-time seed while reopen retains the prior backup bytes."""
    if not isinstance(primary, dict) or not isinstance(backup, dict) or not isinstance(seed, dict):
        return False
    if seed != primary:
        return False
    # A matching plain seed shares the primary's canonical projection when its
    # fields have exact JSON types. Dict equality alone also admits numeric
    # lookalikes, and mapping subclasses can change field lookup.
    matching_plain_snapshots = all(
        type(payload) is dict
        and type(payload.get("schema_version")) is int
        and type(payload.get("project_name")) is str
        and type(payload.get("is_locked")) is bool
        and type(payload.get("updated_at")) is str
        for payload in (primary, seed)
    )
    payloads_to_check = (primary, backup) if matching_plain_snapshots else (primary, backup, seed)
    for payload in payloads_to_check:
        if (
            payload.get("project_name") != project_name
            or self._parse_schema_version(payload) != _SCHEMA_VERSION
            or not isinstance(payload.get("is_locked"), bool)
            or payload != self._backup_payload(payload)
        ):
            return False
    backup_timestamp = backup.get("updated_at")
    primary_timestamp = primary.get("updated_at")
    return (
        isinstance(backup_timestamp, str)
        and isinstance(primary_timestamp, str)
        and backup_timestamp < primary_timestamp
    )


def _recovery_marker_candidate_missing_project_name_is_clean(
    self,
    payload: object,
    expected_project_name: str,
) -> bool:
    """Return ``True`` when a recoverable auxiliary payload only lacks ``project_name``.

    Vault recovery can repair that field deterministically from the caller's
    expected project name, so auxiliary candidates with otherwise canonical
    content should stay available instead of being quarantined. Missing or
    blank ``project_name`` is acceptable here because the caller can restore
    it from the expected project name. Missing ``updated_at`` is also
    acceptable because the caller rewrites the recovered payload with a fresh
    timestamp when no clean timestamp can be donated. Blank ``project_name``
    with a malformed timestamp stays recoverable as long as the remaining
    payload is still supported.
    """

    payload = _unmarked_payload_with_repairable_name(payload)
    if payload is None:
        return False
    if payload.get("project_name") is not None and _payload_supported_without_repairable_fields(self, payload):
        return True
    payload_without_project_name = dict(payload)
    payload_without_project_name.pop("project_name", None)
    if payload_without_project_name.get("updated_at") is None:
        payload_without_project_name.pop("updated_at", None)
    return self._is_supported_payload(payload_without_project_name)


def _recovery_marker_candidate_timestamp(
    self,
    payload: object,
    expected_project_name: str,
    *,
    allow_recovered_from: bool = False,
    allow_missing_project_name: bool = False,
) -> str | None:
    payload = _payload_as_plain_dict(payload)
    if payload is None:
        return None
    if not self._is_recoverable_state(payload, expected_project_name):
        if not (
            allow_missing_project_name
            and _recovery_marker_candidate_missing_project_name_is_clean(self, payload, expected_project_name)
        ):
            return None
    if self._parse_schema_version(payload) is None:
        return None
    if not allow_recovered_from and "recovered_from" in payload:
        return None
    return self._parse_updated_at(payload.get("updated_at"))


def _requires_safe_lock(self, payload: dict[str, object], expected_project_name: str) -> bool:
    if payload.get("project_name") is None:
        return not _recovery_marker_candidate_missing_project_name_is_clean(self, payload, expected_project_name)
    stored_project_name = self._parse_project_name(payload.get("project_name"))
    if stored_project_name is None:
        return True
    return stored_project_name != expected_project_name


def _recovery_marker_cleanup_timestamp(self, payload: object, expected_project_name: str) -> str | None:
    timestamp = _clean_recovery_marker_timestamp(self, payload, expected_project_name)
    if timestamp is None or type(payload) is dict:
        return timestamp
    # A mapping wrapper can expose a different value from its plain snapshot.
    return self._parse_updated_at(payload.get("updated_at"))


def _prefer_recovery_timestamp(primary_updated_at: str | None, backup_updated_at: str | None) -> str | None:
    """Return the newest timestamp available for a recovery rewrite.

    Vault recovery should keep the newest recoverable audit time when the
    primary payload is imperfect but still carries a valid timestamp. This
    mirrors the basket recovery hardening and keeps rewrites deterministic
    without inventing a fresher timestamp when one already exists on disk.
    """

    if primary_updated_at is None:
        return backup_updated_at
    if backup_updated_at is None:
        return primary_updated_at
    return max(primary_updated_at, backup_updated_at)


def _recovery_marker_best_candidate_timestamp(
    self,
    candidate_payloads: tuple[object, ...],
    expected_project_name: str,
) -> str | None:
    # Clean unmarked payloads outrank recovered payloads. Within each group,
    # prefer the newest timestamp, then clean provenance, then input order.
    best_candidate_key: tuple[bool, str, bool, int] | None = None
    for position, candidate_payload in enumerate(candidate_payloads):
        candidate_payload = _payload_as_plain_dict(candidate_payload)
        if candidate_payload is None:
            continue
        candidate_timestamp = _recovery_marker_candidate_timestamp(
            self,
            candidate_payload,
            expected_project_name,
            allow_recovered_from=True,
            allow_missing_project_name=True,
        )
        if candidate_timestamp is None:
            continue
        unmarked = "recovered_from" not in candidate_payload
        audit_clean = not self._needs_audit_quarantine(candidate_payload)
        if unmarked and not audit_clean:
            continue
        candidate_key = (unmarked, candidate_timestamp, audit_clean, -position)
        if best_candidate_key is None or candidate_key > best_candidate_key:
            best_candidate_key = candidate_key
    return best_candidate_key[1] if best_candidate_key is not None else None


def _prefer_recovery_payload(
    self,
    backup_tmp_payload: dict[str, object] | None,
    backup_payload: dict[str, object] | None,
    seed_tmp_payload: dict[str, object] | None,
    seed_payload: dict[str, object] | None,
    tmp_payload: dict[str, object] | None,
    expected_project_name: str,
) -> tuple[dict[str, object] | None, str | None]:
    best_candidate: tuple[dict[str, object] | None, str | None] = (None, None)
    best_candidate_key: tuple[bool, str, bool, int] | None = None
    recovered_candidate: tuple[dict[str, object] | None, str | None] = (None, None)
    recovered_candidate_key: tuple[str, int] | None = None
    # Prefer unmarked sources, falling back to recovered sources with usable
    # timestamps. Within each group, use the timestamp and then source order,
    # with audit-clean unmarked sources winning timestamp ties first.
    for position, (candidate, recovered_source) in enumerate(
        (
            (backup_payload, "backup"),
            (seed_payload, "seed"),
            (backup_tmp_payload, "backup_tmp"),
            (seed_tmp_payload, "seed_tmp"),
            (tmp_payload, "tmp"),
        )
    ):
        if candidate is None:
            continue
        candidate = _payload_as_plain_dict(candidate)
        if candidate is None:
            continue
        if (
            not self._is_recoverable_state(candidate, expected_project_name)
            and not _recovery_marker_candidate_missing_project_name_is_clean(self, candidate, expected_project_name)
            and not _payload_blank_project_name_is_recoverable(self, candidate)
        ):
            continue
        if "recovered_from" in candidate:
            candidate_timestamp = self._recovery_payload_updated_at(candidate)
            if candidate_timestamp is None:
                continue
            recovered_key = (candidate_timestamp, -position)
            if recovered_candidate_key is None or recovered_key > recovered_candidate_key:
                recovered_candidate = (candidate, recovered_source)
                recovered_candidate_key = recovered_key
            continue
        audit_clean = not self._needs_audit_quarantine(candidate)
        if not audit_clean and not _recovery_marker_missing_updated_at_is_clean(
            self,
            candidate,
            expected_project_name,
        ):
            continue
        candidate_timestamp = self._recovery_payload_updated_at(candidate)
        candidate_key = (candidate_timestamp is not None, candidate_timestamp or "", audit_clean, -position)
        if best_candidate_key is None or candidate_key > best_candidate_key:
            best_candidate = (candidate, recovered_source)
            best_candidate_key = candidate_key
    if best_candidate != (None, None):
        return best_candidate
    return recovered_candidate


@dataclass(frozen=True)
class _VaultRecoveryRead:
    """Result of one recovery read, including its quarantine disposition."""

    payload: dict[str, object]
    recovered_source: str | None
    primary_unavailable: bool
    preserve_backup_corrupt: bool
    preserve_seed_corrupt: bool

    def as_tuple(self) -> tuple[dict[str, object], str | None, bool, bool, bool]:
        return (
            self.payload,
            self.recovered_source,
            self.primary_unavailable,
            self.preserve_backup_corrupt,
            self.preserve_seed_corrupt,
        )


@dataclass(frozen=True)
class _VaultReadPlan:
    result: _VaultRecoveryRead
    clear_artifacts: bool = False
    quarantine_source: str | None = None
    salvaged_source: str | None = None


@dataclass(frozen=True)
class _VaultInitialPublication:
    state: VaultState
    rewrite: bool
    timestamp: str | None = None
    recovered_marker: str | None = None
    preserve_primary_corrupt: bool = False
    preserve_current_seed: bool = False


@dataclass(frozen=True)
class _VaultRecoveryRewrite:
    state: VaultState
    required: bool
    timestamp: str | None
    recovered_source: str | None


class _VaultRecoveryPlanner:
    """Pure decisions over current observations at the ordered recovery boundaries."""

    def __init__(self, service: _VaultServiceBase, project_name: str) -> None:
        self.service = service
        self.project_name = project_name

    def select_recovery_source(
        self,
        backup_tmp: dict[str, object] | None,
        backup: dict[str, object] | None,
        seed_tmp: dict[str, object] | None,
        seed: dict[str, object] | None,
        tmp: dict[str, object] | None,
    ) -> tuple[dict[str, object] | None, str | None]:
        return self.service._prefer_recovery_payload(backup_tmp, backup, seed_tmp, seed, tmp, self.project_name)

    @staticmethod
    def nameless_durable_source(payload: dict[str, object] | None, source: str | None) -> bool:
        return source in {"backup", "seed"} and payload is not None and "project_name" not in payload

    def recovery_read(
        self,
        primary: dict[str, object] | None,
        selection: tuple[dict[str, object] | None, str | None],
        backup: dict[str, object] | None,
        seed: dict[str, object] | None,
        *,
        preserve_backup_corrupt: bool,
        preserve_seed_corrupt: bool,
        backup_present: bool,
        seed_present: bool,
    ) -> _VaultReadPlan:
        payload, source = selection
        if payload is None:
            payload = primary
            source = None
        if not isinstance(payload, dict):
            return _VaultReadPlan(
                _VaultRecoveryRead({}, None, primary is None, preserve_backup_corrupt, preserve_seed_corrupt),
                clear_artifacts=payload is None,
            )
        quarantine_backup = source == "backup" and self.service._needs_audit_quarantine(backup)
        quarantine_seed = source == "seed" and self.service._needs_audit_quarantine(seed)
        return _VaultReadPlan(
            _VaultRecoveryRead(
                payload,
                source,
                primary is None or source is not None,
                preserve_backup_corrupt or (backup_present and backup is None) or quarantine_backup,
                preserve_seed_corrupt or (seed_present and seed is None) or quarantine_seed,
            ),
            quarantine_source=source if quarantine_backup or quarantine_seed else None,
        )

    def resolve_auxiliary_salvage(
        self,
        observed: _VaultRecoveryRead,
        backup: dict[str, object] | None,
        seed: dict[str, object] | None,
    ) -> _VaultReadPlan:
        if (
            observed.recovered_source is None
            and observed.primary_unavailable
            and not self.service._is_recoverable_state(observed.payload, self.project_name)
        ):
            for payload, source in ((backup, "backup"), (seed, "seed")):
                if payload is not None:
                    return _VaultReadPlan(
                        replace(observed, payload=payload, recovered_source=source),
                        salvaged_source=source,
                    )
        if observed.recovered_source in {"backup", "seed"} and self.nameless_durable_source(
            _payload_as_plain_dict(observed.payload), observed.recovered_source
        ):
            source = observed.recovered_source
            return _VaultReadPlan(
                _VaultRecoveryRead(
                    {},
                    None,
                    True,
                    observed.preserve_backup_corrupt or source == "backup",
                    observed.preserve_seed_corrupt or source == "seed",
                ),
                quarantine_source=source,
            )
        return _VaultReadPlan(observed)

    def initial_publication(
        self,
        project_root: Path,
        observed: _VaultRecoveryRead,
        backup_payload: dict[str, object] | None,
        seed_payload: dict[str, object] | None,
        normalized_project_name: str | None,
        *,
        primary_support_verified: bool,
    ) -> _VaultInitialPublication:
        """Decide how to publish the observation after any required quarantine."""
        service = self.service
        safe_project_name = self.project_name
        raw_state = observed.payload
        recovered_source = observed.recovered_source
        has_is_locked = "is_locked" in raw_state
        parsed_is_locked = service._parse_is_locked(raw_state.get("is_locked")) if has_is_locked else None
        is_locked = parsed_is_locked if parsed_is_locked is not None else False
        normalized_updated_at = service._parse_updated_at(raw_state.get("updated_at")) if "updated_at" in raw_state else None
        cleanup_timestamp = service._recovery_marker_cleanup_timestamp(raw_state, safe_project_name)
        needs_rewrite = (
            recovered_source is not None
            or service._parse_schema_version(raw_state) != _SCHEMA_VERSION
            or (not primary_support_verified and not service._is_supported_payload(raw_state))
        )
        if has_is_locked and parsed_is_locked is not None and not isinstance(raw_state.get("is_locked"), bool):
            needs_rewrite = True
        if has_is_locked and parsed_is_locked is None:
            is_locked = True
            needs_rewrite = True
        if normalized_project_name is not None and raw_state.get("project_name") != normalized_project_name:
            needs_rewrite = True
        if "updated_at" in raw_state:
            if normalized_updated_at is None:
                needs_rewrite = True
            elif raw_state.get("updated_at") != normalized_updated_at:
                needs_rewrite = True
        if "recovered_from" in raw_state:
            needs_rewrite = True
        if "updated_at" not in raw_state:
            needs_rewrite = True
        if not has_is_locked or service._requires_safe_lock(raw_state, safe_project_name):
            # If metadata does not match directory identity, prefer a safe default.
            is_locked = True
            needs_rewrite = True
        state = VaultState(
            project_name=safe_project_name,
            root_dir=project_root,
            is_locked=is_locked,
        )
        if needs_rewrite:
            preserve_primary_corrupt = bool(
                raw_state
                and recovered_source is None
                and not service._is_recoverable_state(raw_state, safe_project_name)
            )
            return _VaultInitialPublication(
                state,
                rewrite=True,
                timestamp=cleanup_timestamp if recovered_source is None else None,
                recovered_marker=service._recovery_marker(
                    primary_unavailable=observed.primary_unavailable,
                    recovered_source=recovered_source,
                ),
                preserve_primary_corrupt=preserve_primary_corrupt,
            )
        return _VaultInitialPublication(
            state,
            rewrite=False,
            preserve_current_seed=_seed_covers_older_backup(
                service, raw_state, backup_payload, seed_payload, safe_project_name
            ),
        )


    def late_publication(
        self,
        state: VaultState,
        raw_state: dict[str, object],
        primary: dict[str, object] | None,
        selected_payload: dict[str, object] | None,
        selected_snapshot: dict[str, object] | None,
        *,
        selected_source: str | None,
        recovered_source: str | None,
        primary_unavailable: bool,
        backup_was_symlink: bool,
        cleanup_timestamp: str | None,
        primary_recovery_timestamp: str | None,
        candidate_cleanup_timestamp: str | None,
    ) -> _VaultRecoveryRewrite:
        """Decide the late primary rewrite from the two opening observations."""
        service = self.service
        project_name = state.project_name
        is_locked = state.is_locked
        force_rewrite = False

        def keep_lock(observed_lock: bool | None) -> None:
            nonlocal is_locked, force_rewrite
            if observed_lock is not None and observed_lock != is_locked:
                is_locked = observed_lock
                force_rewrite = True

        if selected_payload is None and primary is not None and (
            _payload_missing_project_name_can_preserve_lock_state(service, primary)
            or service._parse_project_name(primary.get("project_name")) == project_name
        ):
            keep_lock(service._parse_is_locked(primary.get("is_locked")))
        if selected_snapshot is not None and _payload_project_name_is_missing_or_blank(selected_snapshot):
            snapshot_lock = selected_snapshot.get("is_locked")
            if isinstance(snapshot_lock, bool):
                keep_lock(snapshot_lock)

        selected_lock = selected_payload.get("is_locked") if isinstance(selected_payload, dict) else None
        if selected_payload is not None and (
            primary is None
            or not service._is_recoverable_state(primary, project_name)
            or (isinstance(selected_lock, bool) and is_locked != selected_lock)
        ):
            # Keep provenance when the primary itself needs recovery.
            recovered_source = selected_source
        if isinstance(selected_lock, bool) and (
            (selected_source == "backup" and backup_was_symlink)
            or _payload_project_name_is_missing_or_blank(selected_payload)
        ):
            keep_lock(selected_lock)
        if (
            primary_unavailable
            and selected_snapshot is not None
            and selected_source in {"backup", "seed"}
            and not _payload_is_canonical_recovered_from_record(service, selected_snapshot)
            and service._parse_project_name(selected_snapshot.get("project_name")) == project_name
        ):
            # A durable auxiliary with repairable optional metadata can keep its
            # parsed lock. The load-start snapshot preserves the original claims
            # when the initial publication already updated a live Mapping wrapper.
            keep_lock(service._parse_is_locked(selected_snapshot.get("is_locked")))
        if selected_snapshot is not None:
            snapshot_name = selected_snapshot.get("project_name")
            snapshot_timestamp = selected_snapshot.get("updated_at")
            if (
                isinstance(snapshot_name, str)
                and not snapshot_name.strip()
                and isinstance(snapshot_timestamp, str)
                and snapshot_timestamp.strip()
                and service._parse_updated_at(snapshot_timestamp) is None
            ):
                # A blank name with a malformed timestamp is rewritten without a marker.
                recovered_source = None
        if selected_source in {"backup_tmp", "seed_tmp", "tmp"} and (
            (selected_snapshot is not None and "recovered_from" in selected_snapshot)
            or (isinstance(selected_payload, dict) and "recovered_from" in selected_payload)
        ):
            recovered_source = None

        timestamp = cleanup_timestamp
        requires_rewrite = force_rewrite or (
            cleanup_timestamp is not None
            and (recovered_source is not None or not service._is_recoverable_state(raw_state, project_name))
        )
        if not requires_rewrite and timestamp is None:
            timestamp = _prefer_recovery_timestamp(primary_recovery_timestamp, candidate_cleanup_timestamp)
            requires_rewrite = timestamp is not None
        if force_rewrite:
            state = VaultState(project_name=project_name, root_dir=state.root_dir, is_locked=is_locked)
        return _VaultRecoveryRewrite(state, requires_rewrite, timestamp, recovered_source)

    @staticmethod
    def clears_temporary_marker(
        selected_source: str | None,
        published_primary: object,
        published_backup: object,
    ) -> bool:
        return (
            selected_source in {"backup_tmp", "seed_tmp", "tmp"}
            and isinstance(published_primary, dict)
            and isinstance(published_backup, dict)
            and "recovered_from" in published_primary
            and "recovered_from" not in published_backup
        )

    @staticmethod
    def backup_repair_timestamp(
        published_primary: object,
        cleanup_timestamp: str | None,
        primary_timestamp: str | None,
        candidate_timestamp: str | None,
    ) -> str | None:
        if isinstance(published_primary, dict):
            published_timestamp = published_primary.get("updated_at")
            if isinstance(published_timestamp, str) and published_timestamp:
                return published_timestamp
        return cleanup_timestamp or primary_timestamp or candidate_timestamp


def _publish_initial_recovery_state(
    service: _VaultServiceBase,
    project_root: Path,
    observed: _VaultRecoveryRead,
    planner: _VaultRecoveryPlanner,
) -> VaultState:
    """Observe the remaining files, then execute the initial publication plan."""
    raw_state = observed.payload
    backup_payload = service._load_payload(service._backup_state_path(project_root))
    seed_payload = service._load_payload(service._seed_state_path(project_root))
    state_path = service._state_path(project_root)
    raw_project_name = raw_state.get("project_name") if "project_name" in raw_state else None
    normalized_project_name = (
        service._parse_project_name(raw_project_name) if raw_project_name is not None else None
    )
    primary_support_verified = False
    if state_path.exists():
        if (
            "is_locked" not in raw_state
            or "project_name" not in raw_state
            or (raw_project_name is not None and normalized_project_name is None)
            or not service._is_supported_payload(raw_state)
        ):
            service._quarantine_invalid_state(project_root)
        else:
            # The rewrite decision sees the same decoded primary snapshot.
            primary_support_verified = type(raw_state) is dict
    publication = planner.initial_publication(
        project_root,
        observed,
        backup_payload,
        seed_payload,
        normalized_project_name,
        primary_support_verified=primary_support_verified,
    )
    if publication.rewrite:
        service._write_state(
            publication.state,
            recovered_from=publication.recovered_marker,
            updated_at=publication.timestamp,
            preserve_primary_corrupt=publication.preserve_primary_corrupt,
            preserve_backup_corrupt=observed.preserve_backup_corrupt,
            preserve_seed_corrupt=observed.preserve_seed_corrupt,
        )
    else:
        backup_written = service._write_backup_payload(project_root, raw_state)
        if not backup_written:
            service._write_seed(project_root, service._backup_payload(raw_state))
        service._clear_recovery_artifacts(
            project_root,
            preserve_seed=publication.preserve_current_seed or not backup_written,
            preserve_backup_corrupt=observed.preserve_backup_corrupt,
            preserve_seed_corrupt=observed.preserve_seed_corrupt,
        )
    return publication.state


@_reports_vault_best_effort_outcome
def _create_or_open(self, root_dir: Path | str, project_name: str):
    """Create or open a vault, preserving load-start evidence across recovery phases."""
    if not isinstance(root_dir, (Path, str)):
        raise TypeError("root_dir must be a Path or str instance")
    if not isinstance(project_name, str):
        raise TypeError("project_name must be a str instance")
    root_dir = Path(root_dir)
    if root_dir.exists() and not root_dir.is_dir():
        raise ValueError(f"vault root is not a directory: {root_dir!r}")
    if _path_uses_symlink_alias(root_dir):
        raise ValueError(f"vault root uses a symlink alias: {root_dir!r}")
    safe_project_name = validate_project_name(project_name)
    planner = _VaultRecoveryPlanner(self, safe_project_name)
    project_root = root_dir / safe_project_name
    if _path_uses_symlink_alias(project_root):
        raise ValueError(f"vault project root uses a symlink alias: {project_root!r}")
    _quarantine_blocking_vault_directory(project_root)
    project_root.mkdir(parents=True, exist_ok=True)
    setattr(self, _VAULT_SOURCE_PAYLOADS_ATTR, {})

    def _peek_payload(path: Path, *, read_symlink: bool = False) -> object | None:
        """Peek at the JSON payload of a file, refusing symlinks unless explicitly requested."""
        if path.is_symlink():
            if not read_symlink:
                return None
        if not path.exists():
            return None
        try:
            payload = json.loads(_read_vault_file_bytes(path, allow_symlink=read_symlink).decode("utf-8"))
        except Exception:
            return None
        source_payloads = getattr(self, _VAULT_SOURCE_PAYLOADS_ATTR, None)
        if (
            isinstance(source_payloads, AbstractMutableMapping)
            and isinstance(payload, AbstractMapping)
            and type(payload) is not dict
        ):
            source_payloads[path] = payload
        return payload

    primary_path = self._state_path(project_root)
    primary_payload = _peek_payload(primary_path)
    # Capture the primary's load-start parse state before any peek-driven
    # quarantine rewrites it. A primary marker is a current corruption signal --
    # and so must survive recovery for audit -- only when the primary file was
    # present but not an auditable mapping at load start. A healthy or absent
    # primary leaves any sibling ``.corrupt.json`` stale and clearable.
    primary_present_at_load = primary_path.exists()
    preserve_primary_corrupt = primary_present_at_load and not isinstance(primary_payload, AbstractMapping)
    # A mapping primary whose required fields (``schema_version`` plus a parseable
    # ``is_locked``) all survived but whose only defect is a present-but-invalid
    # ``project_name`` value loses nothing auditable: the canonical rewrite
    # restores the caller's authoritative name and a safe lock. Its fresh
    # quarantine marker is therefore stale and clearable, unlike a primary that
    # actually dropped a required field (for example a missing ``is_locked``),
    # whose marker is preserved for audit.
    load_start_primary_dict = (
        _payload_as_plain_dict(primary_payload) if isinstance(primary_payload, AbstractMapping) else None
    )
    primary_invalid_project_name_only = (
        isinstance(load_start_primary_dict, dict)
        and "schema_version" in load_start_primary_dict
        and "is_locked" in load_start_primary_dict
        and self._parse_is_locked(load_start_primary_dict.get("is_locked")) is not None
        and isinstance(load_start_primary_dict.get("project_name"), str)
        and self._parse_project_name(load_start_primary_dict.get("project_name")) is None
    )
    primary_payload_wrapper = (
        primary_payload if isinstance(primary_payload, AbstractMapping) and type(primary_payload) is not dict else None
    )
    backup_path = self._backup_state_path(project_root)
    backup_was_symlink = backup_path.is_symlink()
    backup_payload = _peek_payload(backup_path, read_symlink=True)
    if backup_was_symlink:
        _quarantine_path(backup_path)
    backup_payload_wrapper = (
        backup_payload if isinstance(backup_payload, AbstractMapping) and type(backup_payload) is not dict else None
    )
    if primary_path.exists():
        if isinstance(primary_payload, AbstractMapping) and type(primary_payload) is not dict:
            primary_payload = _payload_as_plain_dict(primary_payload)
        if not isinstance(primary_payload, dict):
            # Non-mapping primary payloads are not auditable vault state;
            # preserve the raw file before the canonical rewrite replaces it.
            _quarantine_path(primary_path)

    corrupt_artifacts = _snapshot_existing_corrupt_artifacts(self, project_root)
    # Markers that already existed at load start are the only ones eligible for
    # stale-marker clearing; markers freshly written during this load are absent
    # from this set and stay for audit. Mirrors the load-start rule shared with
    # the basket and context-set stores.
    load_start_corrupt_paths = {path for path, _, _ in corrupt_artifacts}
    # Whether any auxiliary state file was present at load start, captured before
    # ``_read_state`` quarantines an unsalvageable backup/seed out of the way. A
    # corrupt primary rewritten alongside a present auxiliary yields a coherent
    # primary/backup pair, so its quarantine marker is stale.
    auxiliary_present_at_load = (
        self._backup_state_path(project_root).exists() or self._seed_state_path(project_root).exists()
    )
    dirty_auxiliary_artifacts = _snapshot_dirty_auxiliary_artifacts(self, project_root, safe_project_name)
    clean_auxiliary_artifacts = _snapshot_clean_auxiliary_artifacts(self, project_root, safe_project_name)
    source_payloads = getattr(self, _VAULT_SOURCE_PAYLOADS_ATTR, None)
    if isinstance(source_payloads, AbstractMutableMapping):
        if primary_payload_wrapper is not None:
            source_payloads[primary_path] = primary_payload_wrapper
        if backup_payload_wrapper is not None:
            source_payloads[backup_path] = backup_payload_wrapper

    # Keep observation order for timestamp tie-breaking and use the source
    # names for later selection and provenance checks.
    candidate_payloads = {
        "backup": backup_payload,
        "seed": _peek_payload(self._seed_state_path(project_root)),
        "backup_tmp": _peek_payload(self._backup_tmp_state_path(project_root)),
        "seed_tmp": _peek_payload(self._seed_tmp_state_path(project_root)),
        "tmp": _peek_payload(self._tmp_state_path(project_root)),
    }
    candidate_payload_snapshots = {
        source: _payload_as_plain_dict(candidate)
        for source, candidate in candidate_payloads.items()
    }
    # Clear any stale salvage marker from a prior load before ``_read_state`` records
    # whether this load promoted an in-place backup/seed salvage.
    if hasattr(self, _VAULT_SALVAGED_AUX_SOURCE_ATTR):
        delattr(self, _VAULT_SALVAGED_AUX_SOURCE_ATTR)
    load_start = _VaultRecoveryRead(*self._read_state(project_root, safe_project_name))
    raw_state = load_start.payload
    recovered_source = load_start.recovered_source
    primary_unavailable = load_start.primary_unavailable
    preserve_backup_corrupt = load_start.preserve_backup_corrupt
    preserve_seed_corrupt = load_start.preserve_seed_corrupt
    salvaged_aux_source = getattr(self, _VAULT_SALVAGED_AUX_SOURCE_ATTR, None)
    # Preserve quarantine artifacts from this read before publication can clear them.
    corrupt_artifacts = corrupt_artifacts + _snapshot_existing_corrupt_artifacts(self, project_root)
    # Collect the stale sibling markers a healthy/recovered load should not leave
    # behind. A primary/backup/seed marker is cleared unless its source is still a
    # current corruption signal (decided from load-start parse state); orphaned
    # temp-staging markers have no surviving source and are always clearable. The
    # ``finally`` unlink restricts this to markers that pre-existed at load start
    # so freshly quarantined audit artifacts are preserved. Mirrors
    # ``set_store.py::_load`` and ``store.py::_context_basket_store_load``.
    load_clearable_corrupt_paths: list[Path] = []
    # Markers freshly written by this load that are still clearable despite being
    # absent from the load-start snapshot: a mapping primary quarantined solely
    # for an invalid ``project_name`` value loses nothing auditable, so its fresh
    # marker is removed rather than preserved.
    fresh_clearable_corrupt_paths: list[Path] = []
    if primary_invalid_project_name_only:
        fresh_clearable_corrupt_paths.append(self._corrupt_state_path(project_root))
    # An unparseable primary that was successfully superseded by a recovery from a
    # durable or temp auxiliary is no longer a current corruption signal: the
    # rewritten primary is authoritative, so its quarantine marker is stale and
    # cleared like any other recovered artifact. A corrupt primary that fell to a
    # fresh safe-lock default while an auxiliary file was present at load start is
    # likewise resolved -- the rewrite produces a coherent primary/backup pair, so
    # its marker is stale. Only a corrupt primary standing alone with no auxiliary
    # to anchor the rewrite keeps its marker for audit.
    primary_corrupt_superseded_by_recovery = (
        preserve_primary_corrupt
        and primary_unavailable
        and (
            recovered_source in {"backup", "seed", "backup_tmp", "seed_tmp", "tmp"}
            or (recovered_source is None and auxiliary_present_at_load)
        )
    )
    if not preserve_primary_corrupt or primary_corrupt_superseded_by_recovery:
        load_clearable_corrupt_paths.append(self._corrupt_state_path(project_root))
    if not preserve_backup_corrupt:
        load_clearable_corrupt_paths.append(self._corrupt_path_for(self._backup_state_path(project_root)))
    if not preserve_seed_corrupt:
        load_clearable_corrupt_paths.append(self._corrupt_path_for(self._seed_state_path(project_root)))
    load_clearable_corrupt_paths.extend(
        (
            self._corrupt_path_for(self._tmp_state_path(project_root)),
            self._corrupt_path_for(self._backup_tmp_state_path(project_root)),
            self._corrupt_path_for(self._seed_tmp_state_path(project_root)),
        )
    )
    # Leave the seed's live disposition to the read and write paths on a healthy
    # or salvaged primary. They clear stale seeds, but keep an exact current seed
    # live when it protects a newer state than the retained backup. Do not
    # re-create a cleared seed from the load-start clean-auxiliary snapshot.
    primary_loaded_healthy = recovered_source is None and not primary_unavailable
    seed_state_path = self._seed_state_path(project_root)
    # A seed consumed as the recovery source is folded into the rewritten
    # primary/backup and cleared by ``_write_state``; it must not be re-created
    # from the load-start clean-auxiliary snapshot. This covers two recovered
    # seeds: an in-place salvage promotion (recoverable identity with only
    # droppable defects) and a byte-clean seed that normal recovery selected. A
    # seed whose only defect is a repairable missing/blank ``project_name`` is
    # deliberately excluded so its raw payload stays on disk as an audit artifact.
    # Capture this before later branches reassign ``recovered_source``.
    seed_recovered_at_load = salvaged_aux_source == "seed" or (
        recovered_source == "seed"
        and _recovery_marker_candidate_payload_is_clean(self, candidate_payloads["seed"], safe_project_name)
    )
    cleanup_timestamp = self._recovery_marker_cleanup_timestamp(raw_state, safe_project_name)
    primary_recovery_timestamp = None
    candidate_cleanup_timestamp = None
    if cleanup_timestamp is None:
        # Keep a valid timestamp from the primary payload when the payload is
        # otherwise recoverable but not clean enough to donate its own cleanup
        # timestamp directly.
        primary_recovery_timestamp = _recovery_marker_candidate_timestamp(self, raw_state, safe_project_name)
        # When the primary state cannot keep its own timestamp, reuse the
        # closest matching auxiliary source rather than inventing a new audit
        # time.
        candidate_cleanup_timestamp = _recovery_marker_best_candidate_timestamp(
            self,
            tuple(candidate_payloads.values()),
            safe_project_name,
        )
    try:
        project_root.mkdir(parents=True, exist_ok=True)
        (project_root / "attachments").mkdir(exist_ok=True)
        # The first read can quarantine candidates. Reobserve the filesystem
        # before publishing, while retaining the load-start evidence above.
        publication_snapshot = _VaultRecoveryRead(*self._read_state(project_root, safe_project_name))
        state = _publish_initial_recovery_state(self, project_root, publication_snapshot, planner)
        raw_state_payload = _payload_as_plain_dict(raw_state)
        selected_recovery_payload, selected_recovered_source = planner.select_recovery_source(
            candidate_payloads["backup_tmp"],
            candidate_payloads["backup"],
            candidate_payloads["seed_tmp"],
            candidate_payloads["seed"],
            candidate_payloads["tmp"],
        )
        raw_candidate = (
            candidate_payload_snapshots.get(selected_recovered_source)
            if selected_recovered_source is not None else None
        )
        selected_raw_recovery_payload = dict(raw_candidate) if raw_candidate is not None else None
        if (
            primary_unavailable
            and planner.nameless_durable_source(selected_raw_recovery_payload, selected_recovered_source)
        ):
            # The chosen durable auxiliary never carried a ``project_name`` of its
            # own. A blank name (present but empty) is recoverable -- the canonical
            # rewrite restores it from the caller's expected name -- but a truly
            # absent name leaves the auxiliary an untrusted, opaque source whose
            # lock state cannot be vouched for. ``_read_state`` quarantines it for
            # audit; decline to promote it here so recovery falls through to a safe
            # locked default rewrite instead of fabricating an identity and
            # inheriting an unverified unlocked state.
            selected_recovery_payload = None
            selected_recovered_source = None
            selected_raw_recovery_payload = None
        temp_source_path = _vault_temp_source_path(self, project_root, selected_recovered_source)
        if temp_source_path is not None:
            setattr(self, _VAULT_TEMP_SOURCE_PATH_ATTR, temp_source_path)
            source_payloads = getattr(self, _VAULT_SOURCE_PAYLOADS_ATTR, None)
            if (
                isinstance(source_payloads, AbstractMutableMapping)
                and isinstance(selected_recovery_payload, AbstractMapping)
                and type(selected_recovery_payload) is not dict
            ):
                source_payloads[temp_source_path] = selected_recovery_payload
        else:
            try:
                delattr(self, _VAULT_TEMP_SOURCE_PATH_ATTR)
            except AttributeError:
                pass
        rewrite = planner.late_publication(
            state,
            raw_state,
            raw_state_payload,
            selected_recovery_payload,
            selected_raw_recovery_payload,
            selected_source=selected_recovered_source,
            recovered_source=recovered_source,
            primary_unavailable=primary_unavailable,
            backup_was_symlink=backup_was_symlink,
            cleanup_timestamp=cleanup_timestamp,
            primary_recovery_timestamp=primary_recovery_timestamp,
            candidate_cleanup_timestamp=candidate_cleanup_timestamp,
        )
        state = rewrite.state
        recovered_source = rewrite.recovered_source
        rewrite_state = rewrite.required
        if rewrite_state:
            # Re-emit the clean state once so a recoverable source can keep its
            # original audit time even when a quarantined backup or seed must stay
            # on disk for inspection.
            resolved_rewrite_timestamp = rewrite.timestamp
            if resolved_rewrite_timestamp is None and selected_recovery_payload is None:
                # Primary-only recovery has no on-disk timestamp to preserve,
                # so write a fresh canonical value for both the primary and
                # the backup copy. Auxiliary recoveries intentionally keep
                # their null timestamp contract intact.
                resolved_rewrite_timestamp = utc_now_iso()
            rewritten_recovered_from = self._recovery_marker(
                primary_unavailable=primary_unavailable,
                recovered_source=recovered_source,
            )
            if selected_recovered_source in {"backup_tmp", "seed_tmp", "tmp"}:
                rewritten_recovered_from = None
            rewritten_primary_payload = {
                "schema_version": 1,
                "updated_at": resolved_rewrite_timestamp,
                "project_name": state.project_name,
                "is_locked": state.is_locked,
            }
            if rewritten_recovered_from is not None:
                rewritten_primary_payload["recovered_from"] = rewritten_recovered_from
            rewritten_backup_payload = {
                "schema_version": 1,
                "updated_at": resolved_rewrite_timestamp,
                "project_name": state.project_name,
                "is_locked": state.is_locked,
            }
            self._write_state(
                state,
                recovered_from=rewritten_recovered_from,
                updated_at=resolved_rewrite_timestamp,
                preserve_backup_corrupt=preserve_backup_corrupt,
                preserve_seed_corrupt=preserve_seed_corrupt,
            )
            if resolved_rewrite_timestamp is None and recovered_source is not None:
                # A salvaged auxiliary recovery has no on-disk timestamp to
                # preserve, so ``_write_state`` stamps the primary with a fresh
                # canonical value. The backup copy rewritten below must match
                # that same value rather than keeping its null placeholder, so
                # both snapshots stay timestamp-consistent after recovery.
                written_primary = _peek_payload(primary_path)
                if isinstance(written_primary, dict):
                    written_timestamp = written_primary.get("updated_at")
                    if isinstance(written_timestamp, str) and written_timestamp:
                        rewritten_primary_payload["updated_at"] = written_timestamp
                        rewritten_backup_payload["updated_at"] = written_timestamp
            if primary_payload_wrapper is not None:
                _sync_vault_payload_mapping_wrapper(primary_payload_wrapper, _safe_json_value(rewritten_primary_payload))
            if backup_payload_wrapper is not None:
                _sync_vault_payload_mapping_wrapper(backup_payload_wrapper, _safe_json_value(rewritten_backup_payload))
        # Leave the live seed alone on a healthy load. A seed consumed by a
        # rewrite or quarantined for missing identity must stay absent. In the
        # quarantine case the original bytes are in ``.seed.corrupt.json``.
        drop_seed_from_restore = primary_loaded_healthy or seed_recovered_at_load or preserve_seed_corrupt
        restorable_clean_auxiliary_artifacts = (
            tuple(
                snapshot
                for snapshot in clean_auxiliary_artifacts
                if snapshot[0] != seed_state_path
            )
            if drop_seed_from_restore
            else clean_auxiliary_artifacts
        )
        _note_vault_best_effort_shortfall(
            self,
            unrestored=_restore_clean_auxiliary_artifacts(self, restorable_clean_auxiliary_artifacts),
        )

        def _clear_temporary_recovery_marker() -> None:
            recovered_from_temp = selected_recovered_source in {"backup_tmp", "seed_tmp", "tmp"}
            # A peek also registers mapping wrappers for later reconciliation.
            if not recovered_from_temp and not getattr(self, _VAULT_SOURCE_PAYLOADS_ATTR, None):
                return
            published_primary = _peek_payload(primary_path)
            published_backup = _peek_payload(backup_path)
            if planner.clears_temporary_marker(selected_recovered_source, published_primary, published_backup):
                published_primary.pop("recovered_from", None)
                _write_vault_payload(primary_path, published_primary)

        if rewrite_state:
            try:
                _write_vault_payload(backup_path, rewritten_backup_payload)
            except OSError:
                pass
            if primary_payload_wrapper is not None or backup_payload_wrapper is not None:
                final_primary_payload = _peek_payload(primary_path)
                if primary_payload_wrapper is not None and isinstance(final_primary_payload, dict):
                    _sync_vault_payload_mapping_wrapper(primary_payload_wrapper, final_primary_payload)
                final_backup_payload = _peek_payload(backup_path)
                if backup_payload_wrapper is not None and isinstance(final_backup_payload, dict):
                    _sync_vault_payload_mapping_wrapper(backup_payload_wrapper, final_backup_payload)
            _clear_temporary_recovery_marker()
        elif isinstance(backup_payload, AbstractMapping) and not backup_payload:
            # An empty auxiliary payload is not a durable recovery source.
            # Rewrite it to the canonical vault snapshot so later runs do not
            # keep re-reading an unusable backup shell.
            resolved_backup_timestamp = planner.backup_repair_timestamp(
                None, cleanup_timestamp, primary_recovery_timestamp, candidate_cleanup_timestamp
            )
            if resolved_backup_timestamp is None:
                resolved_backup_timestamp = utc_now_iso()
            rewritten_backup_payload = {
                "schema_version": 1,
                "updated_at": resolved_backup_timestamp,
                "project_name": state.project_name,
                "is_locked": state.is_locked,
            }
            try:
                _write_vault_payload(backup_path, rewritten_backup_payload)
            except OSError:
                pass
            if backup_payload_wrapper is not None:
                _sync_vault_payload_mapping_wrapper(backup_payload_wrapper, _safe_json_value(rewritten_backup_payload))
        elif preserve_backup_corrupt:
            # The backup was unsalvageable and copied to its ``.bak.corrupt.json``
            # audit artifact, but the live ``.bak.json`` still holds the rejected
            # payload. Leaving it in place means a later load re-quarantines and
            # re-reads the same broken state, so rewrite the live copy to the
            # canonical vault snapshot. The audit artifact remains the sole record
            # of the rejected payload. Only fires when no recovery rewrite already
            # refreshed the backup above. The timestamp follows the just-written
            # primary so both snapshots stay consistent.
            live_backup_payload = _peek_payload(backup_path)
            if not _payload_is_canonical_vault_snapshot(live_backup_payload, state):
                written_primary = _peek_payload(primary_path)
                resolved_backup_timestamp = planner.backup_repair_timestamp(
                    written_primary, cleanup_timestamp, primary_recovery_timestamp, candidate_cleanup_timestamp
                ) or utc_now_iso()
                rewritten_backup_payload = {
                    "schema_version": 1,
                    "updated_at": resolved_backup_timestamp,
                    "project_name": state.project_name,
                    "is_locked": state.is_locked,
                }
                try:
                    _write_vault_payload(backup_path, rewritten_backup_payload)
                except OSError:
                    pass
                if backup_payload_wrapper is not None:
                    _sync_vault_payload_mapping_wrapper(backup_payload_wrapper, _safe_json_value(rewritten_backup_payload))
        _sync_vault_source_payloads(
            self,
            primary_path,
            preserve_equivalent_raw_wrapper=not rewrite_state,
        )
        _clear_temporary_recovery_marker()
        return state
    finally:
        _note_vault_best_effort_shortfall(
            self,
            unrestored=_restore_existing_corrupt_artifacts(self, corrupt_artifacts),
        )
        if load_clearable_corrupt_paths:
            # Clear only the stale markers that pre-existed at load start (and were
            # just restored above); markers freshly written by this load are absent
            # from the load-start set and stay for audit.
            for corrupt_path in load_clearable_corrupt_paths:
                if corrupt_path in load_start_corrupt_paths:
                    self._unlink_if_exists(corrupt_path)
        for corrupt_path in fresh_clearable_corrupt_paths:
            self._unlink_if_exists(corrupt_path)
        _note_vault_best_effort_shortfall(
            self,
            unrestored=_restore_dirty_auxiliary_artifacts(self, dirty_auxiliary_artifacts),
        )
        _sync_vault_source_payloads(
            self,
            primary_path,
            preserve_equivalent_raw_wrapper=True,
        )
        source_payloads = getattr(self, _VAULT_SOURCE_PAYLOADS_ATTR, None)
        if isinstance(source_payloads, AbstractMutableMapping):
            temp_source_paths = {
                self._tmp_state_path(project_root),
                self._backup_tmp_state_path(project_root),
                self._seed_tmp_state_path(project_root),
            }
            for live_path, data in clean_auxiliary_artifacts:
                if live_path in temp_source_paths:
                    continue
                source_payload = source_payloads.get(live_path)
                if not isinstance(source_payload, AbstractMapping) or type(source_payload) is dict:
                    continue
                try:
                    current_payload = json.loads(_read_vault_file_bytes(live_path).decode("utf-8"))
                    restored_payload = json.JSONDecoder().decode(data.decode("utf-8"))
                except Exception:
                    current_payload = None
                    restored_payload = None
                if isinstance(current_payload, dict) and isinstance(restored_payload, dict) and current_payload != restored_payload:
                    continue
                try:
                    restored_payload = json.JSONDecoder().decode(data.decode("utf-8"))
                except Exception:
                    continue
                restored_payload = _payload_as_plain_dict(restored_payload)
                if restored_payload is None:
                    continue
                _sync_vault_payload_mapping_wrapper(
                    source_payload,
                    restored_payload,
                    preserve_equivalent_raw_wrapper=True,
                )
        try:
            delattr(self, _VAULT_SOURCE_PAYLOADS_ATTR)
        except AttributeError:
            pass
        try:
            delattr(self, _VAULT_TEMP_SOURCE_PATH_ATTR)
        except AttributeError:
            pass


@_reports_vault_best_effort_outcome
def _write_state(
    self,
    state,
    recovered_from: str | None = None,
    updated_at: str | None = None,
    preserve_primary_corrupt: bool = False,
    preserve_backup_corrupt: bool = False,
    preserve_seed_corrupt: bool = False,
    *,
    lock_transition: bool = False,
):
    if not isinstance(state, VaultState):
        raise TypeError("state must be a VaultState instance")
    if recovered_from is not None and not isinstance(recovered_from, str):
        raise TypeError("recovered_from must be a str instance or None")
    if updated_at is not None and not isinstance(updated_at, str):
        raise TypeError("updated_at must be a str instance or None")
    if not isinstance(preserve_primary_corrupt, bool):
        raise TypeError("preserve_primary_corrupt must be a bool instance")
    if not isinstance(preserve_backup_corrupt, bool):
        raise TypeError("preserve_backup_corrupt must be a bool instance")
    if not isinstance(preserve_seed_corrupt, bool):
        raise TypeError("preserve_seed_corrupt must be a bool instance")
    if not isinstance(lock_transition, bool):
        raise TypeError("lock_transition must be a bool instance")
    validate_project_name(state.project_name)
    if _path_uses_symlink_alias(state.root_dir):
        raise ValueError(f"vault project root uses a symlink alias: {state.root_dir!r}")
    corrupt_artifacts = _snapshot_existing_corrupt_artifacts(self, state.root_dir)
    dirty_auxiliary_artifacts = _snapshot_dirty_auxiliary_artifacts(self, state.root_dir, state.project_name)
    try:
        preserve_primary_corrupt, preserve_backup_corrupt, preserve_seed_corrupt = _preserve_existing_corrupt_artifacts(
            self,
            state.root_dir,
            preserve_primary_corrupt=preserve_primary_corrupt,
            preserve_backup_corrupt=preserve_backup_corrupt,
            preserve_seed_corrupt=preserve_seed_corrupt,
        )
        result = _VaultServiceBase._write_state(
            self,
            state,
            recovered_from=recovered_from,
            updated_at=updated_at,
            preserve_primary_corrupt=preserve_primary_corrupt,
            preserve_backup_corrupt=preserve_backup_corrupt,
            preserve_seed_corrupt=preserve_seed_corrupt,
            lock_transition=lock_transition,
        )
        try:
            record: dict[str, object] = {
                "event": "save",
                "timestamp": utc_now_iso(),
                "project_name": state.project_name,
                "is_locked": state.is_locked,
            }
            if recovered_from is not None:
                record["recovered_from"] = recovered_from
            append_audit_record(
                audit_log_path(self._state_path(state.root_dir), self.__class__.__name__),
                record,
                root=state.root_dir,
            )
        except Exception:  # pragma: no cover - audit logging must not block persistence
            pass
        _sync_vault_source_payloads(self, self._state_path(state.root_dir))
        return result
    finally:
        _note_vault_best_effort_shortfall(
            self,
            unrestored=_restore_existing_corrupt_artifacts(self, corrupt_artifacts),
        )
        _note_vault_best_effort_shortfall(
            self,
            unrestored=_restore_dirty_auxiliary_artifacts(self, dirty_auxiliary_artifacts),
        )


def _load_payload(self, path: Path) -> dict[str, object] | None:
    if not isinstance(path, Path):
        raise TypeError("path must be a Path instance")
    if path.is_symlink():
        if path.exists() or path.is_symlink():
            self._quarantine_path(path)
        return None
    try:
        payload = _VaultServiceBase._load_payload(self, path)
    except Exception:
        # Treat any loader failure the same as malformed JSON so the vault
        # can quarantine it instead of surfacing a crash to the engine.
        if path.exists():
            self._quarantine_path(path)
        return None
    source_payloads = getattr(self, _VAULT_SOURCE_PAYLOADS_ATTR, None)
    if isinstance(payload, AbstractMapping) and type(payload) is not dict:
        if not isinstance(source_payloads, AbstractMutableMapping):
            source_payloads = {}
            setattr(self, _VAULT_SOURCE_PAYLOADS_ATTR, source_payloads)
        source_payloads[path] = payload
        payload = _payload_as_plain_dict(payload)
        if payload is None:
            if path.exists():
                self._quarantine_path(path)
            return None
    if not isinstance(payload, AbstractMapping):
        if path.exists():
            # Vault state must remain mapping-shaped. Any other JSON payload
            # is malformed and should be quarantined before higher layers see it.
            self._quarantine_path(path)
        return None
    if "recovered_from" in payload and self._parse_updated_at(payload.get("updated_at")) is None:
        if path.exists():
            self._quarantine_path(path)
        return None
    if payload is None and path.exists():
        # JSON ``null`` is parseable but not valid vault state. Quarantine it
        # so callers never mistake it for a missing file.
        self._quarantine_path(path)
        return None
    return payload


def _is_loadable_payload(self, payload: object) -> bool:
    if isinstance(payload, AbstractMapping) and type(payload) is not dict:
        payload = _payload_as_plain_dict(payload)
        if payload is None:
            return False
    return _VaultServiceBase._is_loadable_payload(self, payload)


def _read_supported_payload(self, path: Path) -> dict[str, object] | None:
    try:
        return _VaultServiceBase._read_supported_payload(self, path)
    except Exception:
        return None


def _is_supported_payload(self, payload: object) -> bool:
    if isinstance(payload, AbstractMapping) and type(payload) is not dict:
        payload = _payload_as_plain_dict(payload)
        if payload is None:
            return False
    return _VaultServiceBase._is_supported_payload(self, payload)


def _primary_state_needs_recovery(self, payload: object, expected_project_name: str) -> bool:
    payload = _payload_as_plain_dict(payload)
    if payload is None:
        return True
    if isinstance(payload, dict) and "recovered_from" in payload:
        return True
    return _VaultServiceBase._primary_state_needs_recovery(self, payload, expected_project_name)


def _needs_audit_quarantine(self, payload: object) -> bool:
    # A clean backup or seed payload that only lacks ``updated_at`` is still
    # recoverable, so let the caller rewrite it without creating a quarantine
    # artifact. Recovered payloads, however, should stay out of the clean
    # recovery path so they can be audited instead of being treated like a
    # fresh source of truth.
    if isinstance(payload, AbstractMapping) and type(payload) is not dict:
        payload = _payload_as_plain_dict(payload)
        if payload is None:
            return True
    if isinstance(payload, dict) and "recovered_from" in payload:
        return True
    if _payload_project_name_is_missing_or_blank(payload):
        if _payload_missing_project_name_is_recoverable(
            self, payload, allow_blank_name_with_malformed_timestamp=True
        ):
            return False
        payload = dict(payload)
        payload.pop("project_name", None)
    return not self._is_supported_payload(payload)


def _quarantine_path_for_state(self, path: Path) -> None:
    _quarantine_path_impl(path, self._corrupt_path_for(path))


def _has_canonical_recovery_marker_and_lock(self, payload: dict[str, object]) -> bool:
    if "recovered_from" not in payload:
        return False
    marker = self._parse_recovered_from(payload.get("recovered_from"))
    return (
        marker is not None
        and payload.get("recovered_from") == marker
        and isinstance(payload.get("is_locked"), bool)
    )


def _payload_is_canonical_recovered_from_record(self, payload: dict[str, object]) -> bool:
    """Return ``True`` for a byte-canonical ``recovered_from`` provenance record.

    Such a record is a well-formed audit artifact: its identity fields are
    already canonical (a :class:`bool` ``is_locked``, a project name and a
    ``recovered_from`` marker that survive a canonical rewrite unchanged) so it
    should be quarantined for audit rather than silently kept. A primary whose
    identity fields still need canonicalization -- a whitespace-padded
    ``project_name``, a string ``is_locked`` such as ``"false"``, or a padded
    marker like ``" BACKUP "`` -- is malformed metadata that recovery salvages in
    place instead. ``updated_at`` is intentionally not inspected because the
    canonical rewrite always normalizes (or donates) it.
    """

    if not _has_canonical_recovery_marker_and_lock(self, payload):
        return False
    project_name = self._parse_project_name(payload.get("project_name"))
    if project_name is None or payload.get("project_name") != project_name:
        return False
    if self._parse_schema_version(payload) is None:
        return False
    return not self._has_unknown_fields(payload)


def _salvageable_primary_payload(self, state_path: Path, expected_project_name: str) -> dict[str, object] | None:
    """Return the primary payload when it only needs a canonical rewrite.

    A primary whose ``project_name`` still matches the vault directory and whose
    ``is_locked`` value still parses is salvageable in place when its only defects
    are *droppable* optional metadata -- a malformed ``updated_at`` or an
    unparseable ``recovered_from`` value that the canonical rewrite discards
    without losing anything worth auditing. Such a primary is the authoritative
    source of truth and must not be displaced by a stale backup or quarantined as
    if it were corrupt. The raw payload is parsed directly here so the salvage
    check never triggers ``_load_payload``'s quarantine side effect on an
    unsupported-but-recoverable primary.

    A primary that carries forensic content worth preserving is *not* salvaged
    here and falls through to the original quarantine/recovery path: an unknown
    field (unexpected state to inspect) or a clean ``recovered_from`` record (a
    well-formed provenance marker that should be quarantined for audit rather than
    silently kept) both stay on the original path.
    """

    return _read_identity_salvageable_payload(self, state_path, expected_project_name)


def _read_identity_salvageable_payload(
    self,
    path: Path,
    expected_project_name: str,
) -> dict[str, object] | None:
    """Shared observation behind the primary and auxiliary salvage policies.

    Reads *path* directly (never through ``_load_payload``, so no quarantine
    side effect) and returns the plain payload when its identity is
    authoritative -- the name canonicalizes to *expected_project_name* and
    ``is_locked`` parses -- its schema version is supported, and it carries
    neither an unknown field nor a byte-canonical ``recovered_from`` record.
    The two named callers decide what a salvageable payload is used for.
    """

    if not path.exists() or path.is_symlink():
        return None
    try:
        payload = json.loads(_read_vault_file_bytes(path).decode("utf-8"))
    except (OSError, ValueError):
        return None
    payload = _payload_as_plain_dict(payload)
    if not isinstance(payload, dict):
        return None
    if not self._is_recoverable_state(payload, expected_project_name):
        return None
    if self._parse_schema_version(payload) is None:
        return None
    if self._has_unknown_fields(payload):
        # An unexpected field is forensic content worth preserving for audit.
        return None
    # The checks above already validated this snapshot's normalized name, schema and fields.
    if _has_canonical_recovery_marker_and_lock(self, payload) and payload.get("project_name") == expected_project_name:
        # A byte-canonical provenance record is preserved/quarantined for audit,
        # not silently kept. A payload that merely needs its identity fields
        # canonicalized (whitespace project_name, string is_locked, padded marker)
        # is malformed metadata and stays salvageable.
        return None
    return payload


def _primary_is_salvageable_in_place(self, state_path: Path, expected_project_name: str) -> bool:
    return _salvageable_primary_payload(self, state_path, expected_project_name) is not None


def _salvageable_auxiliary_payload(self, aux_path: Path, expected_project_name: str) -> dict[str, object] | None:
    """Return a backup/seed payload that should be promoted as the recovered state.

    When the primary is missing or corrupt, ``_prefer_recovery_payload`` rejects an
    otherwise recoverable backup or seed whose ``recovered_from`` provenance marker
    is paired with a malformed ``updated_at`` -- both of those are *droppable*
    optional metadata the canonical rewrite discards. Such an auxiliary still
    carries an authoritative identity (a ``project_name`` that canonicalizes to the
    vault directory and a parseable ``is_locked``), so it must drive the recovered
    lock state rather than falling back to the safe-lock default. The raw payload is
    read directly so this check never triggers ``_load_payload``'s quarantine side
    effect on an unsupported-but-recoverable auxiliary.

    A byte-canonical ``recovered_from`` provenance record (a well-formed audit
    artifact) or an auxiliary carrying an unknown field (forensic content worth
    preserving) is *not* salvaged here -- those stay on the original
    quarantine/recovery path so they remain auditable.
    """

    return _read_identity_salvageable_payload(self, aux_path, expected_project_name)


def _read_state(
    self, root_dir: Path, expected_project_name: str,
) -> tuple[dict[str, object], str | None, bool, bool, bool]:
    """Observe, select and recover one snapshot in filesystem order."""
    if not isinstance(root_dir, (Path, str)):
        raise TypeError("root_dir must be a Path or str instance")
    if not isinstance(expected_project_name, str):
        raise TypeError("expected_project_name must be a str instance")
    planner = _VaultRecoveryPlanner(self, expected_project_name)
    state_path = self._state_path(root_dir)
    primary_payload = _salvageable_primary_payload(self, state_path, expected_project_name)
    if primary_payload is not None:
        # Keep the salvageable primary as the source of truth. The shared
        # cleanup retains stale auxiliary evidence, and the caller's canonical
        # rewrite drops the primary's malformed optional fields.
        backup_present = self._backup_state_path(root_dir).exists()
        seed_present = self._seed_state_path(root_dir).exists()
        backup_payload = self._load_payload(self._backup_state_path(root_dir))
        seed_payload = self._load_payload(self._seed_state_path(root_dir))
        preserve_backup_corrupt, preserve_seed_corrupt = self._finish_retained_primary_read(
            root_dir,
            backup_payload,
            seed_payload,
            backup_present=backup_present,
            seed_present=seed_present,
        )
        if not _seed_covers_older_backup(self, primary_payload, backup_payload, seed_payload, expected_project_name):
            self._clear_seed_state(root_dir)
        return primary_payload, None, False, preserve_backup_corrupt, preserve_seed_corrupt
    # Snapshot raw auxiliaries before the ordered loads may quarantine them so a
    # salvageable backup/seed can still be promoted after recovery declines it.
    backup_salvage = _salvageable_auxiliary_payload(self, self._backup_state_path(root_dir), expected_project_name)
    seed_salvage = _salvageable_auxiliary_payload(self, self._seed_state_path(root_dir), expected_project_name)
    backup_present = self._backup_state_path(root_dir).exists()
    seed_present = self._seed_state_path(root_dir).exists()
    primary_payload = self._load_payload(state_path)
    tmp_payload = self._load_payload(self._tmp_state_path(root_dir))
    backup_tmp_payload = self._load_payload(self._backup_tmp_state_path(root_dir))
    backup_payload = self._load_payload(self._backup_state_path(root_dir))
    seed_tmp_payload = self._load_payload(self._seed_tmp_state_path(root_dir))
    seed_payload = self._load_payload(self._seed_state_path(root_dir))
    preserve_backup_corrupt = self._quarantine_missing_required_metadata(
        self._backup_state_path(root_dir),
        backup_payload,
    )
    preserve_seed_corrupt = self._quarantine_missing_required_metadata(
        self._seed_state_path(root_dir),
        seed_payload,
    )
    if preserve_backup_corrupt:
        backup_payload = None
    if preserve_seed_corrupt:
        seed_payload = None

    primary_needs_recovery = (
        primary_payload is not None
        and self._primary_state_needs_recovery(primary_payload, expected_project_name)
    )
    if primary_payload is not None and not primary_needs_recovery:
        preserve_backup_corrupt, preserve_seed_corrupt = self._finish_retained_primary_read(
            root_dir,
            backup_payload,
            seed_payload,
            backup_present=backup_present,
            seed_present=seed_present,
        )
        self._clear_seed_state(root_dir)
        return primary_payload, None, False, preserve_backup_corrupt, preserve_seed_corrupt

    if primary_needs_recovery:
        self._quarantine_invalid_state(root_dir)
    selection = planner.select_recovery_source(
        backup_tmp_payload,
        backup_payload,
        seed_tmp_payload,
        seed_payload,
        tmp_payload,
    )
    read = planner.recovery_read(
        primary_payload,
        selection,
        backup_payload,
        seed_payload,
        preserve_backup_corrupt=preserve_backup_corrupt,
        preserve_seed_corrupt=preserve_seed_corrupt,
        backup_present=backup_present,
        seed_present=seed_present,
    )
    if read.clear_artifacts:
        self._clear_quarantine_state(
            root_dir,
            preserve_backup_corrupt=read.result.preserve_backup_corrupt,
            preserve_seed_corrupt=read.result.preserve_seed_corrupt,
        )
        self._clear_temporary_state(root_dir)
    if read.quarantine_source == "backup":
        self._quarantine_invalid_backup(root_dir)
    elif read.quarantine_source == "seed":
        self._quarantine_invalid_seed(root_dir)

    # Any selected source has already gone through the ordinary quarantine
    # policy. Only now can the salvage decision use the earlier observations.
    recovery = planner.resolve_auxiliary_salvage(read.result, backup_salvage, seed_salvage)
    if recovery.quarantine_source == "backup":
        self._quarantine_invalid_backup(root_dir)
    elif recovery.quarantine_source == "seed":
        self._quarantine_invalid_seed(root_dir)
    if recovery.salvaged_source is not None:
        setattr(self, _VAULT_SALVAGED_AUX_SOURCE_ATTR, recovery.salvaged_source)
    return recovery.result.as_tuple()


def _parse_project_name(self, value: object) -> str | None:
    """Parse a stored project name, tolerating canonicalizable surrounding whitespace.

    The public :func:`validate_project_name` deliberately rejects names padded
    with leading or trailing whitespace, but a *stored* payload whose only
    project-name defect is that padding still represents a recoverable name: the
    canonical rewrite restores the trimmed value from the caller's expected
    project name. Stripping before validating lets recovery salvage such state in
    place instead of quarantining it and forcing a locked rewrite, while
    genuinely invalid names (for example ``"../bad"``) still fail validation and
    stay quarantined.
    """
    if not isinstance(value, str):
        return None
    try:
        return validate_project_name(value.strip())
    except ValueError:
        return None


def _quarantine_invalid_state(self, root_dir: Path) -> None:
    # A salvageable primary needs only a canonical rewrite, not quarantine;
    # quarantining it would strand a spurious ``.corrupt`` marker that survives
    # the rewrite (the write path preserves pre-existing corrupt artifacts), so
    # engine flows would read phantom corruption after a healthy recovery.
    if _primary_is_salvageable_in_place(self, self._state_path(root_dir), root_dir.name):
        return
    _VaultServiceBase._quarantine_invalid_state(self, root_dir)


def _lock(self, state: VaultState) -> None:
    if not isinstance(state, VaultState):
        raise TypeError("state must be a VaultState instance")
    _VaultServiceBase.lock(self, state)


def _unlock(self, state: VaultState) -> None:
    if not isinstance(state, VaultState):
        raise TypeError("state must be a VaultState instance")
    _VaultServiceBase.unlock(self, state)


@_reports_vault_best_effort_outcome
def _clear_state(self, state: VaultState) -> None:
    if not isinstance(state, VaultState):
        raise TypeError("state must be a VaultState instance")
    if _path_uses_symlink_alias(state.root_dir):
        raise ValueError(f"vault project root uses a symlink alias: {state.root_dir!r}")
    _VaultServiceBase.clear_state(self, state)


class VaultService(_VaultServiceBase):
    """Directory metadata service; never an authority for encrypted-project access.

    This body is the complete list of the hardened steps layered over
    :class:`_VaultServiceBase`. The public entry points validate their
    arguments and then run the hardened recovery and publication path;
    ``create_or_open`` coordinates the open phases and ``_write_state``
    delegates to the base writer. Every other method is inherited unchanged.
    """

    # What the best-effort steps of the latest ``create_or_open``,
    # ``_write_state`` or ``clear_state`` left undone; see
    # :class:`VaultBestEffortOutcome`.
    last_best_effort_outcome: VaultBestEffortOutcome = VaultBestEffortOutcome()

    # Public entry points.
    create_or_open = _create_or_open
    lock = _lock
    unlock = _unlock
    clear_state = _clear_state

    # Read, recovery and publication path.
    _read_state = _read_state
    _write_state = _write_state
    _load_payload = _load_payload
    _read_supported_payload = _read_supported_payload
    _quarantine_invalid_state = _quarantine_invalid_state
    _quarantine_missing_required_metadata = _quarantine_missing_required_metadata
    _quarantine_path = _quarantine_path_for_state
    _auxiliary_state_paths = _auxiliary_state_paths
    _prefer_recovery_payload = _prefer_recovery_payload
    _recovery_marker_cleanup_timestamp = _recovery_marker_cleanup_timestamp

    # Payload classification and parsing.
    _is_loadable_payload = _is_loadable_payload
    _is_supported_payload = _is_supported_payload
    _primary_state_needs_recovery = _primary_state_needs_recovery
    _needs_audit_quarantine = _needs_audit_quarantine
    _requires_safe_lock = _requires_safe_lock
    _parse_project_name = _parse_project_name
    _parse_updated_at = _parse_updated_at
