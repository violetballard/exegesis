"""Project folder moves: verified whole-workspace relocation, where settings are
the commit boundary, and single-project rename, where reopening the moved
project is the commit boundary."""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import shutil
import stat
import tempfile
from uuid import uuid4


class RelocationRecoveryRequired(OSError):
    """Both copies are retained because restoring the settings was uncertain."""


def sync_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def tree_manifest(root: Path) -> dict:
    entries = {}
    if not root.exists():
        return entries
    for path in sorted(root.rglob("*")):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            value = None
        elif stat.S_ISREG(mode):
            with path.open("rb") as stream:
                value = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            raise OSError("Projects contain a symbolic link or unsupported file; nothing was moved.")
        entries[path.relative_to(root).as_posix()] = value
    return entries


def _lock_projects(source: Path, stack: ExitStack) -> None:
    for db in sorted(source.rglob(".exegesis_trust.db.enc")):
        path = db.parent / ".exegesis_trust.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        stream = stack.enter_context(os.fdopen(fd, "a+b"))
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _copy_workspace(source, stage):
    shutil.copytree(source, stage, dirs_exist_ok=True, symlinks=True)


def validate_relocation_destination(source: Path, destination: Path) -> tuple[Path, Path]:
    """Read-only preflight; the mover repeats it before copying."""
    if source.is_symlink() or destination.is_symlink():
        raise ValueError("Choose a real folder, not a symbolic link.")
    source, destination = source.resolve(), destination.resolve()
    if source == destination:
        return source, destination
    if source in destination.parents or destination in source.parents:
        raise ValueError("The new projects folder must not contain, or be inside, the current folder.")
    existed = destination.exists()
    if existed and (not destination.is_dir() or any(destination.iterdir())):
        raise ValueError("Choose an empty folder. Existing files will not be merged or overwritten.")
    if source.exists() and not source.is_dir():
        raise ValueError("The current projects location is not a folder.")
    return source, destination


def _stage_and_verify_workspace(source: Path, stage: Path, before: dict, progress) -> None:
    """Copy the locked source into stage, verify both trees, and make the copy durable."""
    progress("Copying all projects and hidden project data...")
    if source.exists():
        _copy_workspace(source, stage)
    progress("Verifying the copied files...")
    if tree_manifest(stage) != before or tree_manifest(source) != before:
        raise OSError("Project files changed or verification failed. Original projects were kept.")
    for name, digest in before.items():
        if digest is not None:
            with (stage / name).open("rb") as stream:
                os.fsync(stream.fileno())
    for directory in sorted((p for p in stage.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        sync_directory(directory)
    sync_directory(stage)


def _retire_original_workspace(source: Path, retired: Path) -> Path | None:
    """After commit, move the originals aside; return the path that still holds them."""
    if not source.exists():
        return None
    try:
        os.rename(source, retired)
        sync_directory(source.parent)
        return retired
    except OSError:
        return retired if retired.exists() else source


def _remove_retired_workspace(retired: Path) -> bool:
    """Best-effort removal of the moved-aside originals; False keeps them for the user."""
    try:
        shutil.rmtree(retired)
        sync_directory(retired.parent)
    except OSError:
        return False
    return True


def _rollback_uncommitted_publish(source: Path, destination: Path, *, existed: bool, persist_started: bool, activate, persist) -> None:
    """Reopen the originals and remove the published copy; never delete it if recovery fails."""
    try:
        activate(source)
        if persist_started:
            persist(source)
    except BaseException as recovery:
        raise RelocationRecoveryRequired("Relocation needs recovery. Both project folders were preserved; do not edit either copy.") from recovery
    shutil.rmtree(destination)
    if existed:
        destination.mkdir()


class RenameRecoveryRequired(OSError):
    """A failed rename could not be undone; every folder, including any replaced one, is kept."""


def same_project_folder(first: Path, second: Path) -> bool:
    """Compare resolved folders, falling back to the literal paths when resolving fails."""
    try:
        return first.resolve() == second.resolve()
    except OSError:
        return first == second


def _undo_project_rename(old_root: Path, new_root: Path, backup: Path | None, restore) -> None:
    """Put the project and any replaced folder back, then reopen the original project."""
    try:
        if new_root.exists() and not old_root.exists():
            os.replace(new_root, old_root)
        if backup is not None and backup.exists() and not new_root.exists():
            os.replace(backup, new_root)
        restore(old_root)
    except Exception as recovery:
        raise RenameRecoveryRequired("Project rename needs recovery; no folder was deleted.") from recovery


def rename_project_folder(old_root: Path, new_root: Path, *, activate, restore) -> Path | None:
    """Move one project folder to new_root and activate it there.

    An existing new_root is first set aside as a hidden replacement backup. When
    any step up to and including activate(new_root) fails, both folders are put
    back, restore(old_root) reopens the original project and the original error
    is re-raised; if that undo fails, RenameRecoveryRequired is raised and no
    folder is deleted. Only after activation succeeds is the backup removed. A
    returned path is a backup whose removal failed and which still holds the
    replaced project.
    """
    backup = None
    try:
        if old_root.is_symlink() or new_root.is_symlink():
            raise ValueError("Project rename does not follow symbolic links.")
        old_root.parent.mkdir(parents=True, exist_ok=True)
        if new_root.exists():
            backup = new_root.with_name(f".project-replacement-{uuid4().hex}")
            os.replace(new_root, backup)
        os.replace(old_root, new_root)
        activate(new_root)
    except RenameRecoveryRequired:
        # Activation could not determine whether signed publication committed.
        raise
    except Exception:
        _undo_project_rename(old_root, new_root, backup, restore)
        raise
    if backup is None:
        return None
    try:
        shutil.rmtree(backup)
    except OSError:
        return backup
    return None


def relocate_projects(source: Path, destination: Path, *, activate, persist, progress=lambda message: None) -> Path | None:
    """Copy before commit; retain originals on every pre-commit failure.

    activate reopens the same authenticated project; persist must commit settings
    durably. A returned path contains originals whose cleanup could not finish.
    A process crash before persist leaves the old source authoritative; after it,
    the complete verified destination is authoritative, even if cleanup stops.
    """
    source, destination = validate_relocation_destination(source, destination)
    if source == destination:
        return None
    existed = destination.exists()
    # Reject links before acquiring project locks, which must never follow them.
    tree_manifest(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".exegesis-moving-", dir=destination.parent))
    published = persist_started = committed = False
    retired = source.with_name(f".exegesis-moved-{uuid4().hex}")
    retained = None
    try:
        with ExitStack() as locks:
            _lock_projects(source, locks)
            before = tree_manifest(source)
            _stage_and_verify_workspace(source, stage, before, progress)
            if destination.exists():
                destination.rmdir()  # Fails safely if another process populated it.
            os.rename(stage, destination)
            published = True
            sync_directory(destination.parent)
            progress("Opening the verified project and saving its new location...")
            activate(destination)
            if tree_manifest(source) != before:
                raise OSError("Original project files changed during verification; originals were kept.")
            persist_started = True
            persist(destination)
            if tree_manifest(source) != before:
                raise OSError("Original project files changed while saving the location; originals were kept.")
            committed = True
            retained = _retire_original_workspace(source, retired)
        if retained == retired and _remove_retired_workspace(retired):
            retained = None
        return retained
    except BaseException:
        if published and not committed:
            _rollback_uncommitted_publish(
                source, destination, existed=existed, persist_started=persist_started, activate=activate, persist=persist,
            )
        elif not published and existed and not destination.exists():
            destination.mkdir()
        raise
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
