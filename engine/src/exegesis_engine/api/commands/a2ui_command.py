"""The a2ui command: local A2UI promotion candidates and their redacted review.

Validate stores candidates in the encrypted project and review records a
signed decision through an AppAction. List, show and local-inspect read the
selected project. Export writes a redacted review bundle for a verified
project capture. This module owns the review bundle grammar, export target checks and
validation input bounds.
"""

from __future__ import annotations

import hmac
import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from exegesis_engine.api.commands.command_vocabulary import (
    A2UI_ACTIONS,
    A2UI_REVIEW_DECISIONS,
)
from exegesis_engine.api.commands._field_checks import (
    check_artifact_digest,
    check_blocker,
    optional_hex_digest,
    optional_text,
    require_bool,
    require_text,
)
from exegesis_engine.services.a2ui_surface_lifecycle import (
    REVIEW_EXPORT_GENERIC_CARD_TYPE,
    REVIEW_EXPORT_UNKNOWN_CARD_TYPE,
    derive_generic_preview_blueprint,
)
from exegesis_engine.storage._diagnostic_image import (
    _validate_diagnostic_db_path as _validate_a2ui_candidate_store_path,
)
from exegesis_engine.storage.a2ui_candidates import (
    A2UICandidateReviewReader,
    _candidate_review_handle as _candidate_review_handle,
    _is_candidate_review_handle,
)
from exegesis_engine.storage.diagnostic_artifacts import (
    ApplicationProjectSelectionError,
    ProjectStoreArtifacts,
    resolve_application_project,
)
from exegesis_shared.models.a2ui_candidate import (
    A2UICandidateRecord,
    PROMOTION_STATUSES,
    get_candidate_adapter,
    normalize_promotion_reviewer_label,
)
from exegesis_shared.models.a2ui_candidate_store import A2UICandidateStore
from exegesis_shared.models.a2ui_review_preview import (
    V1_PLACEHOLDER_SUBTITLE,
    V1_PLACEHOLDER_TITLE,
    extract_preview_shape,
    placeholder_block,
    resolve_preview,
    v1_default_placeholder_blocks,
    v1_placeholder_action,
)

# Candidate identifiers are untrusted, potentially research-derived values.
# Keep command failures stable so exception strings cannot disclose them.
_A2UI_REDACTED_FAILURE_MESSAGES = {
    # Validation errors originate in untrusted generated candidate payloads.
    # Adapters may include field values in their exception text, so keep the
    # CLI result content-free just like the review and export paths.
    "validate": "A2UI validation input was rejected",
    # Candidate listing traverses every persisted local record.  A corrupt
    # adapter can include a candidate-derived field in its exception text, so
    # this diagnostic must remain content-free as well.
    "list": "A2UI candidate listing failed",
    "review": "A2UI review failed",
    "export": "A2UI candidate export failed",
    # Preview generation traverses a persisted candidate.  A malformed record
    # or adapter must not turn its candidate-derived exception text into a
    # terminal diagnostic.
    "show": "A2UI review preview failed",
    # This path deliberately exposes full local records only after a review
    # handle resolves.  Keep failures content-free: serializer/adaptor errors
    # can otherwise include candidate-derived fields in terminal output.
    "local-inspect": "A2UI local inspection failed",
}

class _A2uiStructuralValidationError(ValueError):
    """A validate refusal this module wrote, whose text holds no candidate value.

    Only this type is shown at the command line; any other exception from the
    validate route, an adapter's included, is answered with the redacted
    sentence, whatever its text says.
    """


class _A2uiInvalidPromotionStatusError(ValueError):
    """A promotion status the caller typed is not one the candidate model knows."""


def _a2ui_validation_failure_reason(exc: Exception) -> str:
    """Return structural validation diagnostics without candidate-derived data.

    The parser emits a small, value-free grammar for malformed envelopes.  It
    is useful to preserve that grammar for the local CLI because it tells an
    operator what to repair, while adapter and schema failures remain redacted
    so generated candidate content never reaches terminal output.
    """
    if isinstance(exc, _A2uiStructuralValidationError):
        return str(exc)
    return _A2UI_REDACTED_FAILURE_MESSAGES["validate"]


_NOT_A_REGULAR_FILE = "not a regular file"
_ANOTHER_ACCOUNTS_FILE = "another account's file"
_FILE_WITH_MORE_NAMES = "a file with more than one name"


def _export_file_problem(file_stat: os.stat_result) -> str | None:
    """Require a regular, single-link file owned by this account before writing."""
    if not stat.S_ISREG(file_stat.st_mode):
        return _NOT_A_REGULAR_FILE
    if file_stat.st_uid != os.getuid():
        return _ANOTHER_ACCOUNTS_FILE
    if file_stat.st_nlink != 1:
        return _FILE_WITH_MORE_NAMES
    return None


A2UI_BLOCKER_STEP = "a2ui-diagnostics"


@dataclass(frozen=True)
class A2uiInput:
    action: str
    file: str | None = None
    id: str | None = None
    output_path: str | None = None
    status: str | None = None
    actor: str | None = None
    project_name: str | None = None
    application_project: Path | None = None

    def __post_init__(self) -> None:
        require_text(self.action, "action")
        if self.action not in A2UI_ACTIONS:
            raise ValueError(f"invalid action: {self.action}")
        optional_text(self.file, "file")
        optional_text(self.id, "id")
        optional_text(self.output_path, "output_path")
        optional_text(self.status, "status")
        if self.actor is not None:
            object.__setattr__(self, "actor", normalize_promotion_reviewer_label(self.actor))
        optional_text(self.project_name, "project_name")


@dataclass(frozen=True)
class A2uiResult:
    ready: bool
    action: str
    file: str | None
    id: str | None
    output_path: str | None
    blocker_step: str
    blocker_reason: str = ""
    status: str | None = None
    actor: str | None = None
    candidate_ids: tuple[str, ...] = ()
    candidate_count: int = 0
    artifact_size_bytes: int | None = None
    artifact_sha256: str | None = None
    review_payload: dict[str, Any] | None = None
    artifact_receipt: str | None = None

    def __post_init__(self) -> None:
        require_bool(self.ready, "ready")
        require_text(self.action, "action")
        optional_text(self.file, "file", allow_blank=True)
        optional_text(self.id, "id", allow_blank=True)
        optional_text(self.output_path, "output_path", allow_blank=True)
        check_blocker(self.blocker_step, self.blocker_reason)
        optional_text(self.status, "status")
        optional_text(self.actor, "actor")
        if not isinstance(self.candidate_ids, tuple):
            raise TypeError("candidate_ids must be a tuple")
        for candidate_id in self.candidate_ids:
            if not isinstance(candidate_id, str):
                raise TypeError("candidate_ids must contain strings")
        if not isinstance(self.candidate_count, int) or isinstance(self.candidate_count, bool):
            raise TypeError("candidate_count must be an integer")
        if self.candidate_count < 0:
            raise ValueError("candidate_count cannot be negative")
        if self.candidate_count != len(self.candidate_ids):
            raise ValueError("candidate_count must match candidate_ids length")
        check_artifact_digest(self.artifact_size_bytes, self.artifact_sha256)
        optional_hex_digest(self.artifact_receipt, "artifact_receipt")
        # ``show`` returns a fixed review-safe bundle while ``local-inspect``
        # deliberately returns the full local record.  Do not let either path
        # carry a mapping subclass across the command boundary: it can
        # synthesize values after the command has performed its redaction
        # checks, which undermines the strict review/export grammar.
        if self.review_payload is not None and type(self.review_payload) is not dict:
            raise TypeError("review_payload must be a plain dictionary or None")
        if self.review_payload is not None:
            # A plain dictionary and its nested values are still mutable by
            # its caller.  Keep the result's review-safe snapshot independent
            # of the input object.
            object.__setattr__(self, "review_payload", deepcopy(self.review_payload))
        # ``show`` is the default review surface, so make its content-free
        # export grammar an invariant of the normalized result as well as the
        # dispatcher.  This prevents a future handler from accidentally
        # constructing a successful review result around a full local record;
        # only the explicitly named ``local-inspect`` path may carry one.
        if (
            self.action == "show"
            and self.review_payload is not None
            and not _is_review_safe_redacted_candidate_bundle(self.review_payload)
        ):
            raise ValueError("show review_payload must use the redacted review grammar")


def _serialize_candidate(record: object) -> dict[str, object]:
    adapter = get_candidate_adapter(getattr(record, "a2ui_version"))
    return adapter.serialize(record)  # type: ignore[no-any-return]


_REVIEW_EXPORT_VALIDATION_STATUSES = frozenset({"valid", "invalid", "fallback"})
_REVIEW_EXPORT_PROMOTION_STATUSES = frozenset(
    {"draft", "under_review", "promoted", "rejected"}
)
# Keep the values written into the review artifact owned by this module.  The
# candidate record may supply an equal (but independently allocated) string;
# the review boundary should never retain a scalar from that record.
_REVIEW_EXPORT_VALIDATION_STATUS_LITERALS = {
    "valid": "valid",
    "invalid": "invalid",
    "fallback": "fallback",
}
_REVIEW_EXPORT_PROMOTION_STATUS_LITERALS = {
    "draft": "draft",
    "under_review": "under_review",
    "promoted": "promoted",
    "rejected": "rejected",
}
_A2UI_EXPORT_RECEIPT_DOMAIN = b"exegesis:a2ui-export-receipt:v1\x00"
_A2UI_EXPORT_RECEIPT_KEY = os.urandom(32)
_A2UI_DIRECTORY_EXPORT_MAX_ATTEMPTS = 8
_DEFAULT_A2UI_REVIEW_EXPORT_FILENAME = "a2ui-review-redacted.json"


def _create_a2ui_export_receipt(
    output_path: str,
    artifact_size_bytes: int,
    artifact_sha256: str,
) -> str:
    """Bind a terminal receipt to the exact protected-write result."""
    payload = (
        output_path.encode("utf-8")
        + b"\x00"
        + str(artifact_size_bytes).encode("ascii")
        + b"\x00"
        + artifact_sha256.casefold().encode("ascii")
    )
    return hmac.new(
        _A2UI_EXPORT_RECEIPT_KEY,
        _A2UI_EXPORT_RECEIPT_DOMAIN + payload,
        sha256,
    ).hexdigest()


def _is_valid_a2ui_export_receipt(result: A2uiResult) -> bool:
    """Verify that terminal-visible export metadata came from one write."""
    if (
        not isinstance(result.output_path, str)
        or not result.output_path
        or type(result.artifact_size_bytes) is not int
        or result.artifact_size_bytes < 0
        or not isinstance(result.artifact_sha256, str)
        or len(result.artifact_sha256) != 64
        or any(character not in "0123456789abcdefABCDEF" for character in result.artifact_sha256)
        or not isinstance(result.artifact_receipt, str)
        or len(result.artifact_receipt) != 64
    ):
        return False
    expected = _create_a2ui_export_receipt(
        result.output_path,
        result.artifact_size_bytes,
        result.artifact_sha256,
    )
    return hmac.compare_digest(expected, result.artifact_receipt)


def redact_a2ui_candidate(record: object) -> dict[str, Any]:
    """Export a fixed review artifact with no candidate-derived content values.

    This boundary must not request a store review bundle: even review-safe
    store representations may grow candidate-specific fields over time.  It
    reads only the minimal normalized record topology required for the fixed
    placeholder preview.
    """
    validation_status = getattr(record, "validation_status", "fallback")
    promotion_status = getattr(record, "promotion_status", "draft")

    # This boundary must emit canonical literals, not merely values which
    # compare equal to the approved enums.  The normal model path supplies
    # plain strings, but keeping the check strict also protects review export
    # from malformed in-memory adapters or test doubles with a custom string
    # subclass that could otherwise serialize candidate-derived content.
    safe_validation_status = (
        _REVIEW_EXPORT_VALIDATION_STATUS_LITERALS.get(validation_status, "fallback")
        if type(validation_status) is str
        else "fallback"
    )
    safe_promotion_status = (
        _REVIEW_EXPORT_PROMOTION_STATUS_LITERALS.get(promotion_status, "draft")
        if type(promotion_status) is str
        else "draft"
    )
    return {
        "candidate_id": "redacted",
        "a2ui_version": 1,
        "validation_status": safe_validation_status,
        "promotion_status": safe_promotion_status,
        "generic_preview": _derive_generic_preview_blueprint(record),
    }


def _open_export_parent_directory(path: Path) -> int:
    """Open (and safely create) ``path.parent`` without following symlinks.

    Parent validation by pathname leaves a window for a directory to be
    swapped after validation. Walk from a trusted directory descriptor and
    retain only descriptor-relative handles, so each component is resolved
    with ``O_NOFOLLOW`` at the moment it is used.
    """
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow:
        raise ValueError("A2UI export target parent cannot be opened safely")
    directory_flags |= nofollow

    parent = path.parent
    # A descriptor-relative walk is only meaningful when every component stays
    # below its selected root.  ``..`` is not a symlink, so O_NOFOLLOW alone
    # would still allow a caller to escape a previously validated directory.
    if ".." in parent.parts:
        raise ValueError("A2UI export target parent cannot contain traversal components")
    if parent.is_absolute():
        parent_fd = os.open("/", directory_flags)
        components = parent.parts[1:]
        # macOS may expose these as system-owned aliases into /private.
        # Canonicalize only when the host confirms that exact alias: Linux
        # commonly has a real /tmp and must retain it as the traversal root.
        if components[:1] in (("tmp",), ("var",)):
            alias = "/" + components[0]
            expected_target = "private/" + components[0]
            if os.path.islink(alias) and os.readlink(alias) == expected_target:
                components = ("private", *components)
    else:
        parent_fd = os.open(".", directory_flags)
        components = parent.parts

    try:
        for component in components:
            if component in ("", "."):
                continue
            try:
                next_fd = os.open(component, directory_flags, dir_fd=parent_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(component, 0o700, dir_fd=parent_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(component, directory_flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = next_fd
        return parent_fd
    except Exception:
        os.close(parent_fd)
        raise


def _open_private_review_export(path: Path, *, exclusive: bool) -> Any:
    """Open a review artifact as an owner-only regular file before writing it."""
    if path.name in ("", ".", ".."):
        raise ValueError("A2UI export target must be a regular file")
    parent_fd = _open_export_parent_directory(path)
    # The directory descriptor is closed on every way out of this block: a
    # refused target must not leave it open for the rest of the process.
    try:
        try:
            existing_mode = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(existing_mode):
                raise ValueError("A2UI export target must be a regular file")
        # O_NONBLOCK ensures a TOCTOU swap to a FIFO cannot make the CLI wait for
        # a reader before fstat rejects the non-regular descriptor.
        flags = os.O_WRONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        if exclusive:
            flags |= os.O_CREAT | os.O_EXCL
        else:
            flags |= os.O_CREAT
        try:
            fd = os.open(path.name, flags, 0o600, dir_fd=parent_fd)
        except FileExistsError:
            # Directory exports use this to advance to the next bounded filename.
            raise
        except OSError as exc:
            # A raced replacement with a FIFO can fail at open (for example, with
            # ENXIO when no reader is attached) before fstat can reject it.
            raise ValueError("A2UI export target must be a regular file") from exc
    finally:
        os.close(parent_fd)
    try:
        file_stat = os.fstat(fd)
        problem = _export_file_problem(file_stat)
        if problem == _NOT_A_REGULAR_FILE:
            raise ValueError("A2UI export target must be a regular file")
        # Another account's file is not made this account's export, even
        # where the process could change its mode.
        if problem == _ANOTHER_ACCOUNTS_FILE:
            raise ValueError("A2UI export target must belong to this account")
        # A file that has a second name is also another file somewhere else:
        # writing the artifact here would replace that file's content and its
        # mode as well. One with no name left would not be at the target.
        if problem is not None:
            raise ValueError("A2UI export target must be a file with one name")
        # For an explicit pre-existing target, make the descriptor private
        # before truncating or serializing replacement content.
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        if not exclusive:
            os.ftruncate(fd, 0)
        return os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise


def _derive_generic_preview_blueprint(record: object) -> dict[str, Any]:
    """Derive a content-free generic preview blueprint from the validated candidate record.

    All text values are replaced by static placeholders. A local diagnostic
    preview can show whatever topology can safely be derived from a legacy
    record. Malformed topology produces a fixed preview.

    Note: This helper provides engine-level blueprint derivation and canonical v1
    normalization for live generated A2UI candidate surfaces, serving as the
    stub export boundary consumed by feat-commands CLI (cross-lane coordination).
    """
    try:
        blueprint = derive_generic_preview_blueprint(record)  # type: ignore[arg-type]
        if _is_review_safe_generic_preview_blueprint(blueprint):
            return _canonicalize_review_safe_generic_preview_blueprint(blueprint)
    except Exception:
        pass
    return {
        "a2ui_version": 1,
        "cards": [
            {
                "type": REVIEW_EXPORT_UNKNOWN_CARD_TYPE,
                "title": V1_PLACEHOLDER_TITLE,
                "subtitle": V1_PLACEHOLDER_SUBTITLE,
                "blocks": v1_default_placeholder_blocks(),
                "actions": [],
            }
        ],
    }


def _is_review_safe_generic_preview_blueprint(blueprint: object) -> bool:
    return bool(extract_preview_shape(blueprint))


def _canonicalize_review_safe_generic_preview_blueprint(
    blueprint: dict[str, Any],
) -> dict[str, Any]:
    """Rebuild a validated preview from literals before it crosses the export boundary.

    The lifecycle service normally returns ordinary JSON containers, but review
    export must not retain a container supplied by another layer.  Rebuilding
    the allowed grammar makes the artifact independent of mutable adapters and
    guarantees that only card/action topology crosses this boundary.
    """
    review, shape = resolve_preview(blueprint)
    if review is not None:
        return review
    if not shape:
        raise ValueError("Invalid review preview blueprint")
    canonical_cards = [
        {
            "type": (
                REVIEW_EXPORT_GENERIC_CARD_TYPE
                if card["type"] == REVIEW_EXPORT_GENERIC_CARD_TYPE
                else REVIEW_EXPORT_UNKNOWN_CARD_TYPE
            ),
            "title": V1_PLACEHOLDER_TITLE,
            "subtitle": V1_PLACEHOLDER_SUBTITLE,
            "blocks": [placeholder_block(kind) for kind in block_types],
            "actions": [v1_placeholder_action(index) for index in range(action_count)],
        }
        for card, (block_types, action_count) in zip(blueprint["cards"], shape)
    ]

    return {
        "a2ui_version": 1,
        "cards": canonical_cards,
    }


def _is_review_safe_redacted_candidate_bundle(bundle: object) -> bool:
    """Require the exact fixed grammar before a review artifact is written.

    ``redact_a2ui_candidate`` is deliberately small, but this final boundary check
    makes the write path fail closed if a future change accidentally adds a
    candidate-derived field or relaxes the placeholder preview contract.
    """
    # Keep the outer artifact container as strict as the nested preview
    # grammar.  A ``dict`` subclass could mutate or synthesize fields between
    # validation and serialization, so only an ordinary JSON-shaped mapping is
    # safe at the review-export boundary.
    if type(bundle) is not dict or set(bundle) != {
        "candidate_id",
        "a2ui_version",
        "validation_status",
        "promotion_status",
        "generic_preview",
    }:
        return False
    candidate_id = bundle.get("candidate_id")
    return (
        # Keep every exported scalar a literal.  Equality alone is not a
        # sufficient boundary check: a string subclass can compare equal to
        # ``"redacted"`` while serializing a candidate-derived identifier.
        type(candidate_id) is str
        and candidate_id == "redacted"
        and type(bundle.get("a2ui_version")) is int
        and bundle["a2ui_version"] == 1
        and type(bundle.get("validation_status")) is str
        and bundle["validation_status"] in _REVIEW_EXPORT_VALIDATION_STATUSES
        and type(bundle.get("promotion_status")) is str
        and bundle["promotion_status"] in _REVIEW_EXPORT_PROMOTION_STATUSES
        and _is_review_safe_generic_preview_blueprint(bundle.get("generic_preview"))
    )


# Bounds on one validate input. The adapter bounds each record, and the
# capability set's max_payload_bytes (512 KiB by default) bounds one payload;
# nothing else bounds a file, which may name a pipe or a device. Every record
# validate accepts is kept in the candidate store (by default the project
# store, which is decrypted whole on each open), and no command-line verb
# removes a candidate. The byte bound is sixteen payloads of the default size;
# the record bound is a round number chosen here, which no document states.
_A2UI_VALIDATION_MAX_INPUT_BYTES = 16 * 512 * 1024
_A2UI_VALIDATION_MAX_RECORDS = 500


def _load_a2ui_candidate_payload(path: Path) -> list[A2UICandidateRecord]:
    # Read at most one byte past the bound, so a source that does not end (a
    # device, or a pipe whose writer keeps writing) is refused, not drained.
    with path.open("rb") as handle:
        data = handle.read(_A2UI_VALIDATION_MAX_INPUT_BYTES + 1)
    if len(data) > _A2UI_VALIDATION_MAX_INPUT_BYTES:
        raise _A2uiStructuralValidationError(
            f"A2UI payload input is larger than {_A2UI_VALIDATION_MAX_INPUT_BYTES} bytes"
        )
    raw = json.loads(data.decode("utf-8"))
    if not isinstance(raw, (dict, list)):
        raise _A2uiStructuralValidationError("A2UI payload must be a JSON object or an array of JSON objects")
    payloads = raw if isinstance(raw, list) else [raw]
    if len(payloads) > _A2UI_VALIDATION_MAX_RECORDS:
        raise _A2uiStructuralValidationError(f"A2UI payload holds more than {_A2UI_VALIDATION_MAX_RECORDS} records")
    candidate_ids: set[str] = set()
    for idx, payload in enumerate(payloads):
        if not isinstance(payload, dict):
            raise _A2uiStructuralValidationError(f"A2UI payload element at index {idx} must be a JSON object")
        if "candidate_id" not in payload:
            raise _A2uiStructuralValidationError(f"A2UI payload element at index {idx} is missing required 'candidate_id'")
        cand_id = payload.get("candidate_id")
        if not isinstance(cand_id, str):
            raise _A2uiStructuralValidationError(f"A2UI payload element at index {idx} has non-string 'candidate_id'")
        if not cand_id.strip():
            raise _A2uiStructuralValidationError(f"A2UI payload element at index {idx} has empty 'candidate_id'")
        if cand_id in candidate_ids:
            # A batch is validated atomically from the command user's point of
            # view.  Allowing a duplicate identity would upsert one local
            # record but return two identical opaque review handles, so the
            # validation result would disagree with later list diagnostics.
            raise _A2uiStructuralValidationError("A2UI validation payload contains duplicate candidate identifiers")
        candidate_ids.add(cand_id)
        a2ui_ver = payload.get("a2ui_version")
        if isinstance(a2ui_ver, str):
            try:
                payload["a2ui_version"] = int(a2ui_ver)
            except ValueError:
                pass
    records: list[A2UICandidateRecord] = []
    for payload in payloads:
        version = payload.get("a2ui_version", 1)
        adapter = get_candidate_adapter(version)
        records.append(adapter.deserialize(payload))
    return records


def _refuse_a2ui_payload_with_promotion_decision(records: list[A2UICandidateRecord]) -> None:
    """Refuse a payload record that arrives with a promotion decision already made.

    A candidate enters the local store as a draft. Putting it under review,
    promoting it or rejecting it is a decision the review action records, with
    its time and its actor; a payload file cannot state it.
    """
    for record in records:
        history = record.promotion_history or []
        if record.promotion_status != "draft" or any(
            not isinstance(entry, dict) or entry.get("status") != "draft"
            for entry in history
        ):
            raise _A2uiStructuralValidationError(
                "A2UI validation payload states a promotion decision; use the review action"
            )


def _a2ui_records_not_yet_stored(
    store: A2UICandidateStore, records: list[A2UICandidateRecord]
) -> list[A2UICandidateRecord]:
    """Return the records the store does not hold, and refuse to replace one it does.

    Validation adds candidates to the local store. A stored candidate also
    carries what happened to it since: its review decisions, its usage outcome
    and its feedback. A payload that names it again is accepted only when it
    says exactly what the store holds, and then nothing is written; one that
    differs is refused before any record of the batch is saved.
    """
    fresh: list[A2UICandidateRecord] = []
    for record in records:
        stored = store.get_candidate(record.candidate_id)
        if stored is None:
            fresh.append(record)
        elif _serialize_candidate(stored) != _serialize_candidate(record):
            raise _A2uiStructuralValidationError(
                "A2UI validation payload names a stored candidate and differs from it"
            )
    return fresh


_A2UI_CANDIDATE_NOT_FOUND = "A2UI candidate not found"
_A2UI_EXPORT_REQUIRES_VERIFIED_CAPTURE = "A2UI export requires a verified project capture"


def _a2ui_project_root(payload: A2uiInput) -> Path:
    from exegesis_engine.config import default_config, validate_project_name

    if payload.application_project is not None:
        return resolve_application_project(payload.application_project, project_name=payload.project_name)
    config = default_config()
    return config.app_data_dir / validate_project_name(payload.project_name or config.default_project_name)


@contextmanager
def _open_a2ui_candidate_store(
    payload: A2uiInput, *, require_existing: bool = False,
) -> Iterator[A2UICandidateReviewReader | None]:
    """Yield candidate reads and review operations from one authenticated project snapshot."""
    project_root = _a2ui_project_root(payload)
    if not ProjectStoreArtifacts.at(project_root).has_canonical_store():
        if require_existing:
            raise ApplicationProjectSelectionError("missing_project")
        yield None
        return
    with A2UICandidateReviewReader.open_existing(project_root) as reader:
        yield reader


def _a2ui_result(payload: A2uiInput, *, ready: bool, **fields: Any) -> A2uiResult:
    """A result of ``payload``'s action, naming the candidate only as 'redacted' unless told otherwise."""
    values: dict[str, Any] = {
        "action": payload.action,
        "file": payload.file,
        "id": "redacted",
        "output_path": payload.output_path,
        "blocker_step": A2UI_BLOCKER_STEP,
    }
    values.update(fields)
    return A2uiResult(ready=ready, **values)


def _a2ui_candidate_not_found(payload: A2uiInput, **fields: Any) -> A2uiResult:
    return _a2ui_result(payload, ready=False, blocker_reason=_A2UI_CANDIDATE_NOT_FOUND, **fields)


def _a2ui_validate_project(payload: A2uiInput) -> A2uiResult:
    if payload.file is None:
        raise ValueError("file path is required for validate action")
    with _open_a2ui_action_project(payload) as service:
        handles = service.validate_project_a2ui_candidates(payload.file)
    return _a2ui_result(
        payload,
        ready=True,
        id="redacted" if len(handles) == 1 else None,
        candidate_ids=handles,
        candidate_count=len(handles),
    )


def _a2ui_list(payload: A2uiInput, reader: A2UICandidateReviewReader, status: str | None) -> A2uiResult:
    candidate_ids = tuple(reader.review_handle(record) for record in reader.list_candidates(status))
    return _a2ui_result(
        payload,
        ready=True,
        id="redacted" if len(candidate_ids) == 1 else None,
        status=status,
        candidate_ids=candidate_ids,
        candidate_count=len(candidate_ids),
    )


@contextmanager
def _open_a2ui_action_project(payload: A2uiInput):
    """Open an existing authenticated project for a CLI AppAction."""
    from exegesis_engine.api.app_service import ExegesisAppService

    project_root = _a2ui_project_root(payload)
    artifacts = ProjectStoreArtifacts.at(project_root)
    if not artifacts.has_regular_encrypted_artifacts():
        raise FileNotFoundError("A2UI action requires an existing encrypted project")
    service = ExegesisAppService()
    try:
        service.open_project(project_root, existing_only=True)
        yield service
    finally:
        service.close()


def _a2ui_review(payload: A2uiInput, status: str | None) -> A2uiResult:
    handle = payload.id
    if handle is None or status not in A2UI_REVIEW_DECISIONS:
        raise ValueError("A2UI review requires an opaque handle and an explicit decision")
    if not _is_candidate_review_handle(handle):
        return _a2ui_candidate_not_found(payload)
    decision = "save" if status == "under_review" else "reject"
    with _open_a2ui_action_project(payload) as service:
        service.review_cli_generated_a2ui_promotion(
            handle, decision=decision, confirmed=True, reviewer_label=payload.actor
        )

    return _a2ui_result(
        payload, ready=True, status=status, candidate_ids=(handle,), candidate_count=1
    )


def _a2ui_show(payload: A2uiInput, reader: A2UICandidateReviewReader, status: str | None) -> A2uiResult:
    if payload.id is None:
        raise ValueError("candidate ID is required for show action")
    record = reader.find_by_handle(payload.id)
    if record is None:
        return _a2ui_candidate_not_found(payload)
    review_payload = redact_a2ui_candidate(record)
    # ``show`` is a review/export surface just like ``export``.  Keep its
    # in-process result behind the same fixed grammar so a future redaction
    # change cannot expose candidate values in the default diagnostic path.
    if not _is_review_safe_redacted_candidate_bundle(review_payload):
        raise ValueError("A2UI review failed fixed-grammar validation")
    return _a2ui_result(
        payload,
        ready=True,
        candidate_ids=(reader.review_handle(record),),
        candidate_count=1,
        review_payload=review_payload,
    )


def _a2ui_local_inspect(payload: A2uiInput, reader: A2UICandidateReviewReader, status: str | None) -> A2uiResult:
    if payload.id is None:
        raise ValueError("candidate ID is required for local-inspect action")
    record = reader.find_by_handle(payload.id)
    if record is None:
        return _a2ui_candidate_not_found(payload)
    return _a2ui_result(
        payload,
        ready=True,
        candidate_ids=(reader.review_handle(record),),
        candidate_count=1,
        review_payload=_serialize_candidate(record),
    )


def _a2ui_export(
    payload: A2uiInput,
    reader: A2UICandidateReviewReader,
    status: str | None,
) -> A2uiResult:
    if payload.id is None:
        raise ValueError("candidate ID is required for export action")
    record = reader.find_by_handle(payload.id)
    if record is None:
        return _a2ui_candidate_not_found(payload, status=status, actor=payload.actor)
    if not reader.has_verified_capture(record):
        return _a2ui_result(
            payload,
            ready=False,
            status=status,
            actor=payload.actor,
            blocker_reason=_A2UI_EXPORT_REQUIRES_VERIFIED_CAPTURE,
        )
    using_default_output = payload.output_path is None
    output_path = Path(
        payload.output_path or _DEFAULT_A2UI_REVIEW_EXPORT_FILENAME
    )
    # Build the review-safe artifact before opening an explicit target so
    # validation or topology normalization failures leave an existing user
    # file intact.
    data = redact_a2ui_candidate(record)
    if not _is_review_safe_redacted_candidate_bundle(data):
        raise ValueError("A2UI review export failed fixed-grammar validation")
    artifact_bytes = (
        json.dumps(data, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    artifact_text = artifact_bytes.decode("utf-8")
    if output_path.exists() and output_path.is_dir():
        export_dir = output_path
        for export_number in range(_A2UI_DIRECTORY_EXPORT_MAX_ATTEMPTS):
            filename = (
                "redacted.json"
                if export_number == 0
                else f"redacted-{export_number}.json"
            )
            output_path = export_dir / filename
            try:
                with _open_private_review_export(output_path, exclusive=True) as handle:
                    handle.write(artifact_text)
            except FileExistsError:
                continue
            break
        else:
            raise ValueError("A2UI export directory has no available redacted artifact name")
    else:
        with _open_private_review_export(
            output_path,
            exclusive=using_default_output,
        ) as handle:
            handle.write(artifact_text)
    artifact_size_bytes = len(artifact_bytes)
    artifact_sha256 = sha256(artifact_bytes).hexdigest()
    rendered_output_path = str(output_path)
    # Do not re-open the pathname after closing the protected descriptor: a
    # caller could replace it with a symlink in that window.  The serialized
    # bytes are the exact bytes written while the descriptor was verified
    # regular.
    return _a2ui_result(
        payload,
        ready=True,
        output_path=rendered_output_path,
        status=status,
        actor=payload.actor,
        blocker_reason="",
        candidate_ids=(reader.review_handle(record),),
        candidate_count=1,
        artifact_size_bytes=artifact_size_bytes,
        artifact_sha256=artifact_sha256,
        artifact_receipt=_create_a2ui_export_receipt(
            rendered_output_path,
            artifact_size_bytes,
            artifact_sha256,
        ),
    )


# Each takes (payload, candidate reader, normalized status).
_A2UI_ACTION_HANDLERS = {
    "list": _a2ui_list,
    "show": _a2ui_show,
    "local-inspect": _a2ui_local_inspect,
}


def run_a2ui(payload: A2uiInput) -> A2uiResult:
    """Manage local A2UI candidates and signed reviews, allowing empty uninitialized lists."""
    return _run_a2ui(payload)


def _run_a2ui(payload: A2uiInput, *, require_existing_project: bool = False) -> A2uiResult:
    status = payload.status
    try:
        action = payload.action
        candidate_handle = payload.id

        if status is not None:
            if not isinstance(status, str):
                raise TypeError("status must be a string")
            status = status.strip().lower()

        if action == "review":
            return _a2ui_review(payload, status)
        if action == "validate":
            return _a2ui_validate_project(payload)

        if action in ("show", "local-inspect", "export") and candidate_handle is None:
            raise ValueError(f"candidate ID is required for {action} action")

        if action == "list" and status is not None and status not in PROMOTION_STATUSES:
            raise _A2uiInvalidPromotionStatusError(f"Invalid promotion status: {status}")

        read_candidates = (
            _open_a2ui_candidate_store(payload, require_existing=True)
            if require_existing_project
            else _open_a2ui_candidate_store(payload)
        )
        with read_candidates as review_snapshot:
            if review_snapshot is None:
                if action == "list":
                    return _a2ui_result(payload, ready=True, status=status)
                return _a2ui_candidate_not_found(payload, status=status, actor=payload.actor)
            if action == "export":
                return _a2ui_export(payload, review_snapshot, status)
            return _A2UI_ACTION_HANDLERS[action](payload, review_snapshot, status)
    except Exception as exc:
        # A no-path export is deliberately exclusive: the default artifact is
        # a review handoff, so silently replacing an earlier handoff would be
        # both surprising and difficult to audit.  Keep the diagnostic useful
        # without including the candidate handle, path, or exception text.
        if (
            payload.action == "export"
            and payload.output_path is None
            and isinstance(exc, FileExistsError)
        ):
            blocker_reason = (
                "A2UI review export already exists; choose an explicit output path"
            )
        elif isinstance(exc, ApplicationProjectSelectionError):
            blocker_reason = f"{_A2UI_REDACTED_FAILURE_MESSAGES[payload.action]} ({exc})"
        elif payload.action == "validate":
            blocker_reason = _a2ui_validation_failure_reason(exc)
        elif payload.action == "list" and isinstance(exc, _A2uiInvalidPromotionStatusError):
            # This exception was produced by the command's own status
            # validation before it opens the candidate store.  The status is
            # caller-supplied, so retaining the established diagnostic is
            # deterministic and cannot disclose persisted candidate content.
            blocker_reason = f"A2UI list failed: {exc}"
        else:
            blocker_reason = _A2UI_REDACTED_FAILURE_MESSAGES[payload.action]
        return _a2ui_result(
            payload,
            ready=False,
            id="redacted" if payload.action in {"show", "local-inspect", "review", "export"} else payload.id,
            status=None if payload.action == "review" and status not in A2UI_REVIEW_DECISIONS else status,
            actor=None if payload.action == "review" else payload.actor,
            blocker_reason=blocker_reason,
        )
