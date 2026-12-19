"""The redacted support bundle: its diagnostics, redaction and private writer.

``generate_diagnostics_dict`` collects the bundle's diagnostics for one
project without opening (and so possibly upgrading) any store: trust-store
and audit-log health and counts read from read-only images within the scan
limits, the extension and embedding-cache probe, and the redacted
environment. It skips database counts that would require authenticating a
project key envelope.  ``sanitize_support_bundle_diagnostics`` withholds the named
content fields, and ``write_redacted_support_bundle`` publishes the archive
atomically into a private parent and verifies it from the open descriptor.
``run_support_bundle_command`` renders the shared handlers in
``diagnostics_commands`` for the module entry point.

Storage owns the database summary and artifact selection. Configuration and
the extension probe are resolved through ``exegesis_engine.api.runtime_commands``
at call time. ``runtime_commands`` re-exports the public names below and
``_SupportBundleTargetError``; ``diagnostics_commands`` reaches the
generator, redaction and writer through ``runtime_commands``.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import stat
import sys
import zipfile
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from exegesis_engine.api.commands.closeout_surface import _M5A_SUPPORT_BUNDLE_REDACTION_EXCLUSIONS
from exegesis_engine.api.commands.command_output import (
    write_command_output as _write_command_output,
)
from exegesis_engine.api.commands.database_report_sections import (
    SUPPORT_BUNDLE_DB_ROLLUP_FIELDS,
    database_status_sections,
    document_status_section,
    format_database_size,
)
from exegesis_engine.api.commands.diagnostics_commands import (
    SUPPORT_BUNDLE_GENERATION_FAILED,
    SUPPORT_BUNDLE_SOURCES_FAILED,
    SupportBundleInput,
    support_bundle_project_refusal,
    support_bundle_sources_summary,
    support_bundle_target,
    write_support_bundle,
)
from exegesis_engine.storage.diagnostic_artifacts import (
    ApplicationProjectSelectionError,
    ProjectAuditArtifacts,
    ProjectStoreArtifacts,
    _has_store_artifact,
    _is_regular_diagnostic_artifact,
    resolve_application_project,
)
from exegesis_engine.storage.diagnostic_metrics import (
    IncompleteDiagnosticStoreError,
    read_auxiliary_audit_event_counts,
    read_support_database_summary,
)
from exegesis_engine.storage.redaction import (
    DIAGNOSTIC_REDACTED,
    redact_diagnostic_environment,
    sanitize_diagnostics,
)


class _SupportBundleTargetError(ValueError):
    """A fixed, caller-safe support-bundle target diagnostic."""


_SUPPORT_BUNDLE_AUDIT_SCAN_MAX_BYTES = 1_000_000


def generate_diagnostics_dict(
    *, project_name: str | None = None, application_project: Path | None = None,
) -> dict[str, object]:
    from exegesis_engine.api import runtime_commands
    from exegesis_engine.config import validate_project_name

    config = runtime_commands.default_config()
    if application_project is None:
        selected_project = validate_project_name(project_name or config.default_project_name)
        project_root = config.app_data_dir / selected_project
    else:
        project_root = resolve_application_project(application_project, project_name=project_name)
        selected_project = project_root.name
    artifacts = ProjectStoreArtifacts.at(project_root)
    trust_db_path, is_legacy = (
        artifacts.selected_db() if application_project is None else (artifacts.canonical_db, False)
    )
    db_present = _has_store_artifact(trust_db_path)
    canonical_a2ui_candidate_count: int | None = None

    db_regular = _is_regular_diagnostic_artifact(trust_db_path) if db_present else False
    db_exists = db_regular
    db_size = trust_db_path.stat().st_size if db_regular else 0
    db_info: dict[str, object] = {
        "exists": db_exists,
        "path": str(trust_db_path),
        "database_size_bytes": db_size,
        "database_size_formatted": format_database_size(db_size),
        "integrity": "check failed" if (db_present and not db_regular) else None,
        "user_version": 0,
        "tables": [],
        "indexing_total_jobs": 0,
        "indexing_jobs_by_status": {},
        "indexing_total_vectors": 0,
        "indexing_vectors_by_model": {},
        "indexing_total_fts_entries": 0,
        "basket_lifecycle_total_items": 0,
        "basket_lifecycle_by_status": {},
        "document_count": 0,
        "documents_by_deletion_state": {
            "active": 0,
            "trashed": 0,
            "permanently_deleted": 0,
        },
        "document_version_count": 0,
    }

    if db_exists:
        try:
            summary = read_support_database_summary(
                trust_db_path, include_candidates=not is_legacy and db_size > 0,
            )
            data = summary.counts
            canonical_a2ui_candidate_count = summary.candidate_count
            if data is None:
                raise RuntimeError("database diagnostics query failed")

            # The same sections the db diagnostics report shows, flattened
            # into this bundle's field names.
            sections = database_status_sections(data)
            db_info.update({
                "integrity": data["integrity"],
                "user_version": data["user_version"],
                "tables": data["tables"],
                **{
                    field: sections[section][key]
                    for field, section, key in SUPPORT_BUNDLE_DB_ROLLUP_FIELDS
                },
            })
        except Exception:
            db_info["integrity"] = "check failed"

    extensions = runtime_commands._probe_extensions_and_embedding_cache()

    # Redacted environment
    redacted_env = redact_diagnostic_environment(os.environ)

    # Check audit database
    audit_db_path, audit_key_path = ProjectAuditArtifacts.at(project_root).selected_db_and_key()
    audit_db_regular = _is_regular_diagnostic_artifact(audit_db_path)
    audit_db_info = {
        "exists": audit_db_regular,
        "path": str(audit_db_path),
        "database_size_bytes": audit_db_path.stat().st_size if audit_db_regular else 0,
        "event_count": 0,
        "events_by_name": {},
    }
    if (
        audit_db_regular
        and _is_regular_diagnostic_artifact(audit_key_path)
        and audit_key_path.stat().st_size >= 32
    ):
        if audit_db_info["database_size_bytes"] > _SUPPORT_BUNDLE_AUDIT_SCAN_MAX_BYTES:
            audit_db_info["event_count"] = None
            audit_db_info["event_scan_skipped"] = "audit database exceeds support bundle scan limit"
        else:
            counts = read_auxiliary_audit_event_counts(audit_db_path, audit_key_path)
            if counts is None:
                audit_db_info["inspection_error"] = True
            else:
                audit_db_info["event_count"] = sum(counts.values())
                audit_db_info["events_by_name"] = counts

    canonical_db_exists = db_exists and not is_legacy
    a2ui_info = {
        "exists": canonical_db_exists,
        "path": str(artifacts.canonical_db),
        "database_size_bytes": db_size if canonical_db_exists else 0,
        "candidate_count": canonical_a2ui_candidate_count or 0,
        "env_override": None,
    }
    if canonical_db_exists and db_size > 0 and canonical_a2ui_candidate_count is None:
        a2ui_info["inspection_error"] = True

    return {
        "python_version": sys.version,
        "platform": sys.platform,
        "app_config": {
            "app_name": config.app_name,
            "default_project_name": config.default_project_name,
            "project_name": selected_project,
        },
        "database": db_info,
        "document_status": document_status_section(db_info),
        "audit_database": audit_db_info,
        "a2ui_database": a2ui_info,
        "extensions": extensions,
        "environment": redacted_env,
    }


def sanitize_support_bundle_diagnostics(value: object) -> object:
    """Redact support-bundle diagnostics, withholding the named content fields."""
    return sanitize_diagnostics(
        value,
        excluded_keys=_M5A_SUPPORT_BUNDLE_REDACTION_EXCLUSIONS,
        replacement=DIAGNOSTIC_REDACTED,
    )


def run_support_bundle_command(
    *,
    output_path: str | None = None,
    project_name: str | None = None,
    sources: bool = False,
    application_project: Path | None = None,
) -> int:
    """Write a redacted support bundle, or print its source summary.

    ``diagnostics_commands`` owns source inspection, target selection and the
    shared writer. An output path of ``sources`` asks for the summary.
    Operational failures print fixed text and exit 1. Known refusals carry a
    stable issue code.
    """
    if not isinstance(sources, bool):
        _write_command_output(SUPPORT_BUNDLE_GENERATION_FAILED)
        return 1
    if not sources and isinstance(output_path, str) and output_path.strip().lower() == "sources":
        sources = True
        output_path = None
    failure = SUPPORT_BUNDLE_SOURCES_FAILED if sources else SUPPORT_BUNDLE_GENERATION_FAILED
    if sources and output_path is not None:
        _write_command_output(failure)
        return 1
    try:
        refusal = support_bundle_project_refusal(project_name, application_project)
    except Exception:
        _write_command_output(failure)
        return 1
    if refusal is not None:
        _write_command_output(f"{failure}: {refusal}")
        return 1
    if sources:
        try:
            summary = support_bundle_sources_summary(project_name, application_project=application_project)
        except ApplicationProjectSelectionError as exc:
            _write_command_output(f"{failure}: {exc}")
            return 1
        except IncompleteDiagnosticStoreError:
            _write_command_output(f"{failure}: unsafe or incomplete project store (incomplete_store)")
            return 1
        except Exception:
            _write_command_output(failure)
            return 1
        _write_command_output(json.dumps(summary, sort_keys=True, indent=2))
        return 0

    try:
        SupportBundleInput(
            output_path=output_path,
            sources=False,
            project_name=project_name,
            application_project=application_project,
        )
        target = support_bundle_target(output_path)
        write_support_bundle(target, project_name, application_project=application_project)
    except ApplicationProjectSelectionError as exc:
        _write_command_output(f"{failure}: {exc}")
        return 1
    except _SupportBundleTargetError:
        _write_command_output(f"{failure}: unsafe output target (unsafe_output_target)")
        return 1
    except Exception:
        _write_command_output(failure)
        return 1
    _write_command_output(f"Redacted support bundle generated at: {target}")
    return 0


def write_redacted_support_bundle(target: Path, diagnostics: dict[str, object]) -> tuple[int, str]:
    """Atomically publish to a private parent and return verified descriptor metadata."""
    manifest = {
        "schema": "exegesis.support_bundle.v1",
        "redacted": True,
        "generated_at": datetime.now(UTC).isoformat(),
        "contents": ["manifest.json", "diagnostics.json"],
        "redaction_exclusions": list(_M5A_SUPPORT_BUNDLE_REDACTION_EXCLUSIONS),
    }
    if target.name in ("", ".", ".."):
        raise _SupportBundleTargetError("support bundle target must be a regular file")
    temporary_name = f".{target.name}.tmp"
    parent_fd = _open_support_bundle_parent_directory(target)
    temporary_created = False
    fd: int | None = None
    try:
        parent_stat = os.fstat(parent_fd)
        if not stat.S_ISDIR(parent_stat.st_mode) or parent_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise _SupportBundleTargetError("support bundle target parent must not be group or world writable")
        try:
            target_mode = os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(target_mode):
                raise _SupportBundleTargetError("support bundle target must not be a symlink")
            if not stat.S_ISREG(target_mode):
                raise _SupportBundleTargetError("support bundle target must be a regular file")
        # Support bundles are redacted, but their diagnostics can still reveal
        # project-level metadata.  Create the temporary artifact with an
        # explicit private mode instead of relying on the caller's umask.
        fd = os.open(
            temporary_name,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=parent_fd,
        )
        temporary_created = True
        # Keep the descriptor open until the pathname is promoted.  A writable
        # output directory permits another process to replace the temporary
        # entry after we finish writing it; the descriptor lets us reject that
        # replacement rather than publishing bytes different from our digest.
        with os.fdopen(fd, "w+b", closefd=False) as handle:
            with zipfile.ZipFile(handle, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("manifest.json", json.dumps(manifest, sort_keys=True, indent=2))
                archive.writestr("diagnostics.json", json.dumps(diagnostics, sort_keys=True, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
            artifact_size_bytes = handle.tell()
            artifact_digest = sha256()
            handle.seek(0)
            while chunk := handle.read(64 * 1024):
                artifact_digest.update(chunk)
        descriptor_stat = os.fstat(fd)
        temporary_stat = os.stat(temporary_name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(temporary_stat.st_mode)
            or temporary_stat.st_dev != descriptor_stat.st_dev
            or temporary_stat.st_ino != descriptor_stat.st_ino
        ):
            # The pathname is no longer ours, so leave the replacement alone.
            temporary_created = False
            raise _SupportBundleTargetError("support bundle temporary artifact was replaced")
        os.replace(temporary_name, target.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        # The rename consumed our temporary entry.  From this point a new entry
        # with that name belongs to another writer and exception cleanup must
        # never unlink it.
        temporary_created = False
        published_stat = os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(published_stat.st_mode)
            or published_stat.st_dev != descriptor_stat.st_dev
            or published_stat.st_ino != descriptor_stat.st_ino
        ):
            # A replacement can still race the identity check immediately before
            # rename.  Do not report descriptor-derived metadata for that entry.
            raise _SupportBundleTargetError("support bundle published artifact was replaced")
        # An in-place rewrite preserves the inode, so verify both the bytes and
        # file-change metadata from the still-open descriptor before returning.
        # The parent is private to the caller, preventing an untrusted writer
        # from racing the final verification through the published pathname.
        before_verification = os.fstat(fd)
        if before_verification.st_size != artifact_size_bytes:
            raise _SupportBundleTargetError("support bundle published artifact was modified")
        published_digest = sha256()
        os.lseek(fd, 0, os.SEEK_SET)
        while chunk := os.read(fd, 64 * 1024):
            published_digest.update(chunk)
        after_verification = os.fstat(fd)
        if (
            published_digest.digest() != artifact_digest.digest()
            or after_verification.st_size != artifact_size_bytes
            or after_verification.st_dev != before_verification.st_dev
            or after_verification.st_ino != before_verification.st_ino
            or after_verification.st_mtime_ns != before_verification.st_mtime_ns
            or after_verification.st_ctime_ns != before_verification.st_ctime_ns
        ):
            raise _SupportBundleTargetError("support bundle published artifact was modified")
        return artifact_size_bytes, artifact_digest.hexdigest()
    except Exception:
        if temporary_created:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary_name, dir_fd=parent_fd)
        raise
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent_fd)


def _open_support_bundle_parent_directory(target: Path) -> int:
    """Open (and safely create) a support-bundle parent without following links."""
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow:
        raise _SupportBundleTargetError("support bundle target parent cannot be opened safely")
    directory_flags |= nofollow
    parent = target.parent
    if ".." in parent.parts:
        raise _SupportBundleTargetError("support bundle target parent cannot contain traversal components")
    components = parent.parts[1:] if parent.is_absolute() else parent.parts
    # macOS exposes /tmp and /var as system-owned aliases into /private.  Use
    # the real root only when that exact platform alias is present; arbitrary
    # caller-controlled links remain rejected by the descriptor walk below.
    if parent.is_absolute() and components[:1] in (("tmp",), ("var",)):
        alias = "/" + components[0]
        if os.path.islink(alias) and os.readlink(alias) == "private/" + components[0]:
            components = ("private", *components)
    parent_fd = os.open("/" if parent.is_absolute() else ".", directory_flags)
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
    except Exception as exc:
        os.close(parent_fd)
        if isinstance(exc, OSError) and exc.errno in (errno.ENOTDIR, errno.ELOOP):
            raise _SupportBundleTargetError("support bundle target parent cannot be opened safely") from exc
        raise
