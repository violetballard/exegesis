from __future__ import annotations

import http.client
import logging
import math
import os
import secrets
import shutil
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from functools import partial
from itertools import chain
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable
from .partial_download import DownloadCancelled, RangeNotHonored, open_partial
from . import manifest as _manifest_module
from .env_settings import read_env_number
from .model_verification import open_verified_private_model
from .path_checks import _is_reg_mode, _is_symlink_or_unknown
from .verified_file import (
    UnverifiedFileError,
    _is_private_regular_metadata,
    _owned_by_current_user,
    _private_directory_problem,
    _regular_file_snapshot,
    _snapshots_match,  # re-exported: tests import it from this module
    hash_open_regular_file,
    open_hashed_regular_file,
    open_no_follow,
)


def _make_private_directories(path: Path) -> None:
    """Create ``path`` and every missing ancestor with mode ``0o700``.

    ``Path.mkdir(parents=True, mode=...)`` applies the mode to the last
    component only and creates the ancestors with the process default, so a
    first run below a missing parent left that parent open to the umask.
    """
    try:
        path.mkdir(mode=0o700, exist_ok=True)
    except FileNotFoundError:
        if path.parent == path:
            raise
        _make_private_directories(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)


def _hash_stable_regular_file(
    path: Path | str, expected_metadata: os.stat_result, *, private: bool
) -> tuple[str, os.stat_result] | None:
    """Hash a file opened without following links, or return ``None``.

    The opened file must be the regular file ``expected_metadata`` described
    (taken by ``lstat`` before the open) and must stay unchanged while it is
    hashed; with ``private`` it must also pass the private model-file
    contract (see ``verified_file.hash_open_regular_file``).  A failed open
    or check returns ``None``.  Returns the hex digest with the final
    metadata, the snapshot a verification cache may key on.
    """
    try:
        descriptor = open_no_follow(path)
    except OSError:
        return None
    try:
        return hash_open_regular_file(
            descriptor, expected_metadata=expected_metadata, private=private
        )
    except UnverifiedFileError:
        return None
    finally:
        os.close(descriptor)


from .asset_transport import (
    MODEL_ASSET_TIMEOUT_SECONDS,
    ModelAssetTransport,
    hermetic_transport_blocked,
    open_model_asset,
)
from .manifest import (
    EXEGESIS_MODEL_ASSET_USER_AGENT,
    NOMIC_Q8_MODEL_BYTES,
    ModelManifest,
    validate_retry_policy,
)

# Model downloader for Exegesis RAG models
logger = logging.getLogger(__name__)

ChunkFetcher = Callable[[str], Iterable[bytes]]

# One transfer of the pinned asset may take at most this long.  The socket
# timeout bounds a single wait only, so a connection that keeps delivering a
# trickle would otherwise hold the download thread, a cancel and a discard
# indefinitely.  At the limit the attempt fails like any other network error,
# and the resumable path continues from the staged bytes on the next attempt.
MODEL_TRANSFER_DEADLINE_SECONDS = 2 * 60 * 60
_TRANSFER_READ_BYTES = 1024 * 1024
_monotonic = time.monotonic


class ModelState(str, Enum):
    MISSING = "missing"
    DOWNLOADING = "downloading"
    READY = "ready"
    UNAVAILABLE = "unavailable"


class ModelDownloadError(RuntimeError):
    """Raised when the local Nomic model cannot be acquired or verified."""


# The failures of one download attempt that a later attempt may not repeat:
# the connection failed (``OSError`` covers urllib's ``URLError`` and
# ``HTTPError``, socket timeouts and resets; ``http.client.HTTPException`` a
# broken HTTP exchange), or the transfer or its verification failed in a way
# this module reports as ``ModelDownloadError`` (an unexpected status, a
# truncated, oversized or late stream, a digest mismatch).  Anything else ends
# the download at once and is raised unchanged: a refused staged entry, cache
# directory or redirect, and errors no retry can cure.
_RETRYABLE_DOWNLOAD_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    http.client.HTTPException,
    ModelDownloadError,
)


def default_app_support_dir() -> Path:
    env_dir = os.environ.get("EXEGESIS_APP_SUPPORT_DIR")
    if env_dir is not None:
        env_dir = env_dir.strip()
    if env_dir:
        if "\x00" in env_dir:
            logger.warning("EXEGESIS_APP_SUPPORT_DIR contains null bytes")
        else:
            return Path(env_dir)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Exegesis"
    if sys.platform.startswith("win"):
        return Path.home() / "AppData" / "Local" / "Exegesis"
    return Path.home() / ".local" / "share" / "exegesis"


def verified_cached_model_path() -> Path | None:
    """Probe the default verified model cache without creating or cleaning it."""
    try:
        support_dir = default_app_support_dir().absolute()
        model_dir = support_dir / "rag-models"
        _require_private_support_directory(support_dir)
        _require_private_model_cache_directory(model_dir, kind="cache")
        manifest = _manifest_module.default_model_manifest()
        path = model_dir / manifest.model_name
        os.close(open_verified_private_model(path, manifest.sha256))
        return path
    except (OSError, ValueError):
        return None


SUPPORTS_DIR_FD = (
    os.open in getattr(os, "supports_dir_fd", set())
    and os.unlink in getattr(os, "supports_dir_fd", set())
)

# ``os.supports_dir_fd`` never lists ``os.replace``.  ``os.replace`` and
# ``os.rename`` share one implementation, and the set records their common
# directory-descriptor support under ``os.rename`` only.  Probing for
# ``os.replace`` therefore reported no support on every platform and left the
# verified install on the path-based fallback.
SUPPORTS_REPLACE_DIR_FD = (
    os.rename in getattr(os, "supports_dir_fd", set())
)


def _support_dir_uses_symlink_alias(path: Path) -> bool:
    """Return whether a lexical support-directory component is a symlink.

    This check deliberately precedes ``resolve()``: resolving a child below a
    linked parent would otherwise make the cache appear to be under an ordinary
    support directory while creating ``rag-models`` outside that boundary.
    Platform root aliases such as macOS ``/var`` remain acceptable so normal
    temporary-directory and application-support paths keep working.
    """

    candidate = path.absolute()
    while candidate != candidate.parent:
        try:
            # Darwin exposes ``/var`` and ``/tmp`` as root-level aliases for
            # their private counterparts.  They are operating-system aliases,
            # not user-controlled redirects, and rejecting them breaks normal
            # macOS temporary/app-support locations.  Any nested link is still
            # rejected before ``resolve()`` can hide it.
            is_darwin_root_alias = (
                sys.platform == "darwin"
                and candidate.parent == Path(candidate.anchor)
                and candidate.name in {"tmp", "var"}
            )
            if _is_symlink_or_unknown(candidate) and not is_darwin_root_alias:
                return True
        except (OSError, RuntimeError):
            return True
        candidate = candidate.parent
    return False


def _require_private_model_cache_directory(path: Path, *, kind: str) -> None:
    try:
        metadata = path.lstat()
    except (FileNotFoundError, NotADirectoryError) as err:
        raise ValueError(f"rag model {kind} directory is missing") from err
    if _is_symlink_or_unknown(path):
        raise ValueError(f"rag model {kind} directory cannot be a symlink")
    problem = _private_directory_problem(metadata)
    if problem is not None:
        raise ValueError(f"rag model {kind} {problem}")


def _require_private_support_directory(path: Path) -> None:
    # Check lexical ancestors every time so a replaced parent cannot redirect cache access.
    if _support_dir_uses_symlink_alias(path):
        raise ValueError("rag model support directory cannot use a symlink alias")
    _require_private_model_cache_directory(path, kind="support")


class _StagedEntry:
    """One download attempt's staging file in the model cache.

    It owns the cache-directory descriptor (where the platform has
    directory descriptors), the staging file's name and, for a resumable
    entry, the descriptor that holds its lock until the attempt ends.  Every
    step that addresses the entry (open, hash, install, removal) goes
    through the descriptor when there is one and by path below the
    rechecked cache directory otherwise, so the download loop never chooses
    between the two.

    A resumable entry (``.<model>.<sha256>.part``) is kept when the attempt
    ends, so the next attempt continues from its bytes, unless ``discard``
    was called.  A one-shot entry (``.<model>.<random>.tmp``) is always
    removed unless it was installed.
    """

    def __init__(self, downloader: ModelDownloader, manifest: ModelManifest, *, resumable: bool) -> None:
        self._downloader = downloader
        self._manifest = manifest
        self.resumable = resumable
        self._keep = resumable
        self._name: str | None = (
            f".{manifest.model_name}.{manifest.sha256}.part" if resumable
            else f".{manifest.model_name}.{secrets.token_hex(16)}.tmp"
        )
        self._directory_fd: int | None = None
        self._partial_fd: int | None = None
        self._fd: int | None = None

    def _path(self) -> Path:
        return self._downloader.model_dir / self._name

    def open(self) -> None:
        """Create the one-shot entry, or open and lock the resumable one.

        The descriptor walk rejects a parent symlink introduced after the
        downloader's earlier checks; without directory descriptors the
        cache directory is rechecked just before the path-based open.
        """
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        flags |= getattr(os, "O_BINARY", 0)
        if SUPPORTS_DIR_FD:
            self._directory_fd = self._downloader._open_private_model_directory()
            fd = (open_partial(self._name, dir_fd=self._directory_fd, limit=NOMIC_Q8_MODEL_BYTES)
                  if self.resumable else os.open(self._name, flags, 0o600, dir_fd=self._directory_fd))
        else:
            self._downloader._require_private_model_directory()
            fd = (open_partial(str(self._path()), limit=NOMIC_Q8_MODEL_BYTES)
                  if self.resumable else os.open(str(self._path()), flags, 0o600))
        if self.resumable:
            self._partial_fd = fd
        self._fd = fd

    def file(self):
        """Return the opened entry as a binary file positioned at its start.

        Closing the file closes a one-shot entry's descriptor; a resumable
        entry's descriptor stays open, and locked, until ``release``.
        """
        try:
            return os.fdopen(self._fd, "r+b" if self.resumable else "wb", closefd=not self.resumable)
        except Exception:
            if self._partial_fd is None:
                os.close(self._fd)
            raise

    def discard(self) -> None:
        """Remove the entry when the attempt ends, even a resumable one."""
        self._keep = False

    def sha256(self) -> str:
        """Hash the entry again, opened without following a link."""
        if SUPPORTS_DIR_FD and self._directory_fd is not None:
            return self._downloader._compute_sha256_from_directory_entry(self._directory_fd, self._name)
        return self._downloader._compute_sha256_path(self._path(), is_temporary=True)

    def install(self, target_path: Path) -> None:
        """Rename the verified entry to the model's cache name.

        With directory descriptors the rename stays bound to the cache
        directory that was opened and checked; otherwise both names are
        resolved by path.  The entry no longer exists under its staging name
        afterwards, so ``release`` removes nothing.
        """
        if SUPPORTS_DIR_FD and self._directory_fd is not None and SUPPORTS_REPLACE_DIR_FD:
            os.replace(
                self._name,
                self._manifest.model_name,
                src_dir_fd=self._directory_fd,
                dst_dir_fd=self._directory_fd,
            )
        else:
            os.replace(self._path(), target_path)
        self._name = None

    def release(self) -> None:
        """End the attempt: remove the entry unless kept or installed, then close.

        Removal is best effort.  The resumable entry's lock is released only
        here, after any rename, so no other download can open it meanwhile.
        """
        if self._name is not None and not self._keep:
            try:
                if SUPPORTS_DIR_FD and self._directory_fd is not None:
                    os.unlink(self._name, dir_fd=self._directory_fd)
                else:
                    self._path().unlink()
            except Exception:
                pass
        if self._partial_fd is not None:
            os.close(self._partial_fd)
        if self._directory_fd is not None:
            try:
                os.close(self._directory_fd)
            except OSError:
                pass


class ModelDownloader:
    def __init__(
        self,
        support_dir: Path | None = None,
        *,
        chunk_fetcher: ChunkFetcher | None = None,
        range_fetcher: Callable[[str, int], Iterable[bytes]] | None = None,
        transport: ModelAssetTransport | None = None,
        stale_expiry_seconds: float | None = None,
    ):
        if chunk_fetcher is not None and not callable(chunk_fetcher):
            raise TypeError("chunk_fetcher must be a callable or None")
        if range_fetcher is not None and not callable(range_fetcher):
            raise TypeError("range_fetcher must be a callable or None")
        if transport is not None and not callable(transport):
            raise TypeError("transport must be a callable or None")
        if support_dir is not None:
            if not isinstance(support_dir, (str, Path)):
                raise TypeError("support_dir must be a string or Path")
            if "\x00" in str(support_dir):
                raise ValueError("support_dir cannot contain null bytes")

        if stale_expiry_seconds is not None:
            if isinstance(stale_expiry_seconds, bool) or not isinstance(stale_expiry_seconds, (int, float)):
                raise TypeError("stale_expiry_seconds must be a float, integer, or None")

        if stale_expiry_seconds is None:
            resolved_expiry = read_env_number("EXEGESIS_RAG_STALE_EXPIRY_SECONDS", 1800.0, log=logger)
        else:
            resolved_expiry = stale_expiry_seconds

        if not math.isfinite(resolved_expiry):
            raise ValueError("stale_expiry_seconds must be finite")
        if resolved_expiry < 0:
            raise ValueError("stale_expiry_seconds must be a non-negative float")

        # Filesystem side effects only happen after all parameter validation has succeeded
        # Keep the checked pathname lexical.  ``resolve()`` after the alias
        # checks would follow a support-root symlink swapped in just before
        # assignment, turning that attacker-controlled target into the trusted
        # cache root.  ``absolute()`` makes relative input stable without
        # dereferencing any component.
        support_dir = Path(support_dir or default_app_support_dir()).absolute()
        # ``resolve`` would silently follow a support-root link before the
        # cache-directory checks below can see it.  The fixed local model must
        # stay under the application's support root, rather than an arbitrary
        # redirected location.
        if _support_dir_uses_symlink_alias(support_dir):
            raise ValueError("rag model support directory cannot use a symlink alias")
        # Create and verify the application support root before deriving the
        # cache below it.  A private ``rag-models`` directory alone is not a
        # sufficient boundary when its parent can be replaced by another local
        # account between validation and temporary-file creation.
        # Raises ValueError if the directory is missing or ENOTDIR. Other
        # OSError subclasses (e.g. PermissionError) propagate raw.
        try:
            _make_private_directories(support_dir)
        except (FileNotFoundError, NotADirectoryError) as err:
            raise ValueError("rag model support directory is missing") from err
        if _support_dir_uses_symlink_alias(support_dir):
            raise ValueError("rag model support directory cannot use a symlink alias")
        self.support_dir = support_dir
        self._require_private_support_directory()
        self.model_dir = self.support_dir / "rag-models"
        # Do not rely on the process umask to make a newly-created cache safe:
        # an inherited permissive umask would otherwise make this first-run
        # directory fail the private-cache contract below.
        _make_private_directories(self.model_dir)
        self._require_private_model_directory()
        default_fetcher = (
            self._fetch_url_chunks if transport is None else partial(self._fetch_url_chunks, transport=transport)
        )
        self._chunk_fetcher = chunk_fetcher or default_fetcher
        self._range_fetcher = range_fetcher or (default_fetcher if chunk_fetcher is None else None)
        self._download_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._model_states: dict[str, ModelState] = {}
        self._verification_cache: dict[tuple[str, str], tuple[int, int, int, int, int]] = {}

        logger.info("ModelDownloader initialized with stale expiry: %.1f seconds", resolved_expiry)
        self._clean_stale_temp_files(resolved_expiry)

    def _clean_stale_temp_files(self, expiry_seconds: float) -> None:
        """Remove expired staging entries that no download can still use.

        Retention rule: a one-shot ``.*.tmp`` file and a resumable ``.part``
        entry named for anything but the pinned model and digest are removed
        once older than ``expiry_seconds``.  The ``.part`` entry for the
        pinned digest is kept, since the next download resumes from it; a
        change of the pinned digest would otherwise orphan it forever.
        """
        try:
            # Recheck immediately before scanning.  The cache directory is
            # created during initialization, but a replacement between that
            # step and cleanup must not redirect stale-file handling outside
            # app support.
            self._require_private_model_directory()
            now = time.time()
            resumable = f".{_manifest_module.NOMIC_Q8_MODEL_NAME}.{_manifest_module.NOMIC_Q8_SHA256}.part"
            orphaned_parts = (p for p in self.model_dir.glob(".*.part") if p.name != resumable)
            for p in chain(self.model_dir.glob(".*.tmp"), orphaned_parts):
                # Never follow a temporary-file symlink while deciding what
                # can be deleted.  A stale link is harmless and must not make
                # the cleanup path inspect an external cache entry.
                metadata = p.lstat()
                if stat.S_ISREG(metadata.st_mode):
                    try:
                        mtime = metadata.st_mtime
                        if now - mtime > expiry_seconds:
                            p.unlink()
                            logger.info("Cleaned up stale model download temp file: %s", p)
                        else:
                            logger.debug("Skipping young temp file (possibly active download): %s", p)
                    except Exception as clean_err:
                        logger.debug("Could not check or unlink temp file %s: %s", p, clean_err)
        except Exception as err:
            logger.debug("Error while scanning for stale temp files: %s", err)

    def _require_private_support_directory(self) -> None:
        """Reject an app-support root that can redirect the model cache."""
        _require_private_support_directory(self.support_dir)

    def _require_private_model_directory(self) -> None:
        """Reject a cache directory that can be redirected or modified by others."""
        # The support root is the parent authority for ``rag-models``.  Check
        # it on every cache use so a post-construction replacement cannot
        # redirect temporary downloads outside application support.
        self._require_private_support_directory()
        _require_private_model_cache_directory(self.model_dir, kind="cache")

    def _open_private_model_directory(self) -> int:
        """Open the cache through no-follow descriptors and return its descriptor.

        Path validation alone cannot close the gap between checking a parent and
        creating a temporary model file: a parent can be renamed and replaced by
        a symlink in that interval.  Descending one component at a time through
        directory descriptors means a replacement is rejected instead of being
        followed, and subsequent temp-file and rename operations remain bound to
        the opened cache directory.
        """
        if not SUPPORTS_DIR_FD:
            raise NotImplementedError("dir_fd is not supported on this platform")
        self._require_private_model_directory()
        path = self.model_dir.absolute()
        parts = list(path.parts)
        if len(parts) >= 2:
            root_component = Path(parts[0], parts[1])
            try:
                # First-component symlink resolution is a deliberate, bounded accommodation for tempdir paths like /var -> /private/var.
                if _is_symlink_or_unknown(root_component):
                    resolved_root = root_component.resolve()
                    parts = [parts[0], *resolved_root.parts[1:], *parts[2:]]
            except (OSError, RuntimeError):
                pass

        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        directory_fd = None
        try:
            directory_fd = os.open(parts[0], flags)
            for component in parts[1:]:
                child_fd = os.open(component, flags, dir_fd=directory_fd)
                prev_fd = directory_fd
                directory_fd = child_fd
                try:
                    os.close(prev_fd)
                except OSError:
                    pass
            problem = _private_directory_problem(os.fstat(directory_fd))
            if problem is not None:
                raise ValueError(f"rag model cache {problem}")
            return directory_fd
        except BaseException as err:
            if directory_fd is not None:
                try:
                    os.close(directory_fd)
                except OSError:
                    pass
            if isinstance(err, OSError):
                raise ValueError(f"failed to open private model directory: {err}") from err
            raise

    @staticmethod
    def _compute_sha256_entry(path_or_name: str | Path, *, dir_fd: int | None = None, is_temporary: bool = False) -> str:
        """Hash a regular file or directory entry opened without following links.

        A failed open propagates as ``OSError``; an entry that is not a
        regular file, or that changes while it is hashed, is a
        ``ModelDownloadError`` so the download loop treats it as a failed
        attempt.
        """
        try:
            hashed = open_hashed_regular_file(path_or_name, dir_fd=dir_fd)
        except UnverifiedFileError as err:
            entry = "temporary model cache entry" if is_temporary else "model cache entry"
            if str(err) == "not a regular file":
                raise ModelDownloadError(f"{entry} is not a regular file") from err
            raise ModelDownloadError(f"{entry} {err}") from err
        os.close(hashed.descriptor)
        return hashed.sha256

    @staticmethod
    def _compute_sha256_from_directory_entry(directory_fd: int, entry_name: str) -> str:
        """Hash a no-follow cache entry addressed relative to ``directory_fd``."""
        return ModelDownloader._compute_sha256_entry(entry_name, dir_fd=directory_fd, is_temporary=True)

    @staticmethod
    def _compute_sha256_path(path: Path, *, is_temporary: bool = False) -> str:
        """Hash a regular file given by path."""
        return ModelDownloader._compute_sha256_entry(path, is_temporary=is_temporary)

    def get_model_path(self, manifest: ModelManifest) -> Path:
        manifest.validate()
        # Callers use this accessor in non-blocking availability checks as
        # well as before opening the model.  Revalidate the cache boundary so
        # a post-construction directory replacement cannot yield a path that
        # appears to be a trusted app-support asset.
        self._require_private_model_directory()
        return self.model_dir / manifest.model_name

    def compute_sha256(self, file_path: Path | str) -> str:
        """Return the digest of the regular file at ``file_path``.

        The file is opened without following a link and must stay unchanged
        while it is hashed, like every other model-file hash in this package.
        """
        if not isinstance(file_path, (str, Path)):
            raise TypeError("file_path must be a string or Path")
        normalized = str(file_path)
        if "\x00" in normalized:
            raise ValueError("file_path cannot contain null bytes")
        hashed = open_hashed_regular_file(file_path)
        os.close(hashed.descriptor)
        return hashed.sha256

    def verify_sha256(self, file_path: Path | str, expected_sha256: str) -> bool:
        if not isinstance(file_path, (str, Path)):
            raise TypeError("file_path must be a string or Path")
        if not isinstance(expected_sha256, str):
            raise TypeError("expected_sha256 must be a string")
        if "\x00" in expected_sha256:
            raise ValueError("expected_sha256 cannot contain null bytes")
        normalized_file_path = str(file_path)
        if "\x00" in normalized_file_path:
            raise ValueError("file_path cannot contain null bytes")
        normalized_expected = expected_sha256.strip().lower()
        file_path = Path(file_path)
        try:
            metadata = file_path.lstat()
        except OSError:
            logger.info("SHA256 verification failed: %s is not a regular file or does not exist", file_path)
            return False
        if not _is_reg_mode(metadata.st_mode):
            logger.info("SHA256 verification failed: %s is not a regular file", file_path)
            return False

        hashed = _hash_stable_regular_file(file_path, metadata, private=False)
        if hashed is None:
            logger.info("SHA256 verification failed: %s could not be opened safely or changed while being hashed", file_path)
            return False
        actual_sha256 = hashed[0]
        is_ok = actual_sha256 == normalized_expected
        if is_ok:
            logger.debug("SHA256 verification passed for model file %s.", file_path.name)
        else:
            logger.info("SHA256 verification failed for model file %s. Expected: %s (normalized: %s), Got: %s", file_path.name, expected_sha256, normalized_expected, actual_sha256)
        return is_ok

    def _is_verified_private_cache_file(self, target_path: Path, expected_sha256: str) -> bool:
        """Return whether a cache entry is a verified, private regular file.

        A hard link can make bytes outside app support appear as a normal cache
        file.  Require a single-link regular file so the verified asset is
        actually owned by this cache entry rather than another filesystem path.
        """
        try:
            metadata = target_path.lstat()
        except FileNotFoundError:
            return False
        if not _is_private_regular_metadata(metadata):
            return False

        stat_key = _regular_file_snapshot(metadata)
        cache_key = (str(target_path.absolute()), expected_sha256.strip().lower())
        with self._cache_lock:
            if self._verification_cache.get(cache_key) == stat_key:
                return True

        # A cache entry can disappear after lstat (for example during a
        # concurrent cleanup); it is then simply not a usable verified asset.
        hashed = _hash_stable_regular_file(target_path, metadata, private=True)
        if hashed is None:
            return False
        digest, final_metadata = hashed
        is_ok = digest == expected_sha256.strip().lower()
        if is_ok:
            with self._cache_lock:
                self._verification_cache[cache_key] = _regular_file_snapshot(final_metadata)
        return is_ok

    def is_model_cached(self, manifest: ModelManifest) -> bool:
        """Return whether the manifest's asset is a verified private cache entry.

        Consumers use this rather than ``Path.is_file()`` plus ``verify_sha256``
        so availability checks cannot accept a symlink or hard link that points
        outside the app-support model cache.
        """
        manifest.validate()
        try:
            self._require_private_model_directory()
            return self._is_verified_private_cache_file(
                self.get_model_path(manifest), manifest.sha256
            )
        # This is a status probe used by the non-blocking indexing path.  A
        # cache directory replaced after construction is unavailable just like
        # a missing model; surface it as a cache miss so callers can retain
        # the FTS-only fallback rather than failing a save/status check.
        except (OSError, ValueError):
            return False

    def get_model_state(self, manifest: ModelManifest) -> ModelState:
        """Return explicit model download/cache state for status reporting."""
        manifest.validate()
        with self._state_lock:
            initial_state = self._model_states.get(manifest.model_name)
            if initial_state == ModelState.DOWNLOADING:
                return ModelState.DOWNLOADING

        cached = False
        try:
            cached = self.is_model_cached(manifest)
        except Exception:
            cached = False

        with self._state_lock:
            current_state = self._model_states.get(manifest.model_name)
            if current_state == ModelState.DOWNLOADING:
                return ModelState.DOWNLOADING
            if cached:
                self._model_states[manifest.model_name] = ModelState.READY
                return ModelState.READY
            if current_state == ModelState.UNAVAILABLE:
                return current_state
            if current_state == ModelState.READY:
                self._model_states[manifest.model_name] = ModelState.MISSING

        return ModelState.MISSING

    def discard_partial(self, manifest: ModelManifest) -> None:
        manifest.validate()
        with self._download_lock:
            directory_fd = self._open_private_model_directory() if SUPPORTS_DIR_FD else None
            name = f".{manifest.model_name}.{manifest.sha256}.part"
            entry = name if directory_fd is not None else self.model_dir / name
            fd = None
            try:
                self._require_private_model_directory()
                try:
                    fd = open_partial(entry, dir_fd=directory_fd, limit=NOMIC_Q8_MODEL_BYTES)
                except (ValueError, OSError) as refused:
                    if isinstance(refused, FileNotFoundError) or stat.S_ISDIR(
                        os.stat(entry, dir_fd=directory_fd, follow_symlinks=False).st_mode
                    ):
                        raise
                    # A staged entry that fails the ownership checks (wrong mode,
                    # another owner, a second link, too large) used to be kept
                    # forever: no download could resume it and no discard removed
                    # it. Removing the name reads no byte of it and leaves any
                    # other name of the same file, or a link's target, untouched.
                    os.unlink(entry, dir_fd=directory_fd)
                    return
                os.unlink(entry, dir_fd=directory_fd)
            finally:
                if fd is not None:
                    os.close(fd)
                if directory_fd is not None:
                    os.close(directory_fd)

    def _resumable_staged_bytes(self, manifest: ModelManifest) -> int:
        """Return the size of a staged entry the next attempt can resume, or 0.

        Only the shape that ``open_partial`` accepts counts (a private, single
        link regular file of the current owner, no larger than the asset), so
        a refused entry never lowers the free-space requirement.  The entry is
        examined with ``lstat`` only; no byte of it is read.
        """
        if self._range_fetcher is None:
            return 0
        try:
            metadata = (self.model_dir / f".{manifest.model_name}.{manifest.sha256}.part").lstat()
        except OSError:
            return 0
        if (
            not _is_reg_mode(metadata.st_mode)
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or not _owned_by_current_user(metadata)
            or not 0 <= metadata.st_size <= NOMIC_Q8_MODEL_BYTES
        ):
            return 0
        return metadata.st_size

    def _serve_verified_cache(self, manifest: ModelManifest, target_path: Path, *, after_lock: bool) -> bool:
        """Return whether the cache entry verifies, marking the model ready if so.

        ``download_model`` asks once before taking the download lock and once
        after, since another thread may have installed the model meanwhile.
        A verification error counts as an invalid cache entry.
        """
        where = " after acquiring lock" if after_lock else ""
        try:
            cache_ok = self._is_verified_private_cache_file(target_path, manifest.sha256)
        except Exception as verify_err:
            logger.warning(
                "Failed to verify SHA256 of cached model path %s%s: %s. Treating as invalid cache.",
                target_path,
                where,
                verify_err,
            )
            return False
        if not cache_ok:
            return False
        with self._state_lock:
            self._model_states[manifest.model_name] = ModelState.READY
        note = "after lock, " if after_lock else ""
        try:
            size_mb = target_path.stat().st_size / (1024 * 1024)
            logger.info("Local model %s verified and loaded from cache (%s%.1f MB).", manifest.model_name, note, size_mb)
        except Exception:
            if after_lock:
                logger.info("Local model %s verified and loaded from cache (after lock).", manifest.model_name)
            else:
                logger.info("Local model %s verified and loaded from cache.", manifest.model_name)
        return True

    def _remove_invalid_cache_entry(self, manifest: ModelManifest, target_path: Path) -> None:
        """Remove whatever occupies the cache name so a verified install can replace it."""
        # ``Path.exists()`` is false for a dangling symlink.  Check the
        # link explicitly so an invalid cache entry is removed before the
        # verified temporary download is atomically installed.
        if not (target_path.exists() or _is_symlink_or_unknown(target_path)):
            return
        try:
            # Never traverse a cache symlink.  Besides leaving a stale
            # entry behind, treating a linked directory as a directory
            # risks operating on a path outside app support.
            if _is_symlink_or_unknown(target_path):
                target_path.unlink()
            elif target_path.is_dir():
                shutil.rmtree(target_path)
            else:
                target_path.unlink()
        except FileNotFoundError:
            # Lost removal race: entry was removed concurrently. Proceed.
            logger.debug("Cache path %s vanished during removal attempt", target_path)
        except Exception as unlink_err:
            if target_path.exists() or _is_symlink_or_unknown(target_path):
                logger.warning("Failed to delete invalid/corrupted cached model %s: %s", target_path, unlink_err)
                # Do not continue into the install path with an entry we
                # could not remove.  In particular, an existing directory
                # makes ``os.replace`` fail repeatedly, and retrying a
                # local permission or filesystem error delays the
                # non-blocking FTS-only fallback without making progress.
                raise ModelDownloadError(
                    f"Cannot replace invalid/corrupted cached model {manifest.model_name}: {unlink_err}"
                ) from unlink_err
            logger.warning("Cache removal attempt on %s failed but path is now absent: %s", target_path, unlink_err)

    def _require_free_space(self, manifest: ModelManifest) -> None:
        """Refuse a download the cache volume has no room for.

        An unreadable volume is logged and does not block the attempt.
        """
        try:
            usage = shutil.disk_usage(self.model_dir)
            # Hard minimum of 150MB free space required for nomic-q8, configurable via env var.
            # Bytes already staged for a resumed transfer need no new space.
            min_space_mb = read_env_number("EXEGESIS_RAG_MIN_DISK_SPACE_MB", 150.0, log=logger)
            staged_mb = self._resumable_staged_bytes(manifest) / (1024 * 1024)
            min_space_mb = max(0.0, min_space_mb - staged_mb)

            if usage.free < min_space_mb * 1024 * 1024:
                raise ModelDownloadError(
                    f"Insufficient disk space on {self.model_dir}: "
                    f"need at least {min_space_mb:.1f}MB, but only {usage.free / (1024*1024):.1f}MB is available."
                )
        except OSError as space_err:
            logger.warning("Could not verify free disk space: %s", space_err)

    def download_model(self, manifest: ModelManifest, *, retries: int = 3, initial_backoff: float = 0.5) -> Path:
        manifest.validate()
        self._require_private_model_directory()
        validate_retry_policy(retries, initial_backoff)
        target_path = self.get_model_path(manifest)
        if self._serve_verified_cache(manifest, target_path, after_lock=False):
            return target_path

        env_offline = os.environ.get("EXEGESIS_RAG_OFFLINE", "")
        if env_offline is not None:
            if "\x00" in str(env_offline):
                logger.warning("EXEGESIS_RAG_OFFLINE contains null bytes")
                env_offline = ""
        if str(env_offline).strip().lower() in ("1", "true", "yes", "on"):
            with self._state_lock:
                self._model_states[manifest.model_name] = ModelState.UNAVAILABLE
            raise ModelDownloadError(
                f"Offline mode is active via EXEGESIS_RAG_OFFLINE; "
                f"cannot download model {manifest.model_name} from remote R2 storage."
            )


        with self._download_lock:
            self._require_private_model_directory()
            if self._serve_verified_cache(manifest, target_path, after_lock=True):
                return target_path

            with self._state_lock:
                self._model_states[manifest.model_name] = ModelState.DOWNLOADING

            try:
                self._remove_invalid_cache_entry(manifest, target_path)
                self._require_free_space(manifest)

                backoff = initial_backoff
                last_exc = None
                for attempt in range(1, retries + 1):
                    logger.info(
                        "Downloading model %s from %s (attempt %d/%d)",
                        manifest.model_name,
                        manifest.r2_url,
                        attempt,
                        retries,
                    )
                    staged = _StagedEntry(self, manifest, resumable=self._range_fetcher is not None)
                    try:
                        return self._stage_fetch_verify_install(staged, manifest, target_path)
                    except DownloadCancelled:
                        staged.discard()
                        raise
                    except _RETRYABLE_DOWNLOAD_ERRORS as e:
                        last_exc = e
                        if attempt == retries:
                            break
                        self._log_retry(attempt, e, backoff)
                    finally:
                        staged.release()
                    # Wait only after ``release`` has dropped the staged
                    # entry's lock and the directory descriptor.
                    time.sleep(backoff)
                    backoff *= 2.0

                raise ModelDownloadError(
                    f"Failed to download model {manifest.model_name} after {retries} attempts: {last_exc}"
                ) from last_exc
            except BaseException:
                with self._state_lock:
                    self._model_states[manifest.model_name] = ModelState.UNAVAILABLE
                raise

    def _stage_fetch_verify_install(self, staged: _StagedEntry, manifest: ModelManifest, target_path: Path) -> Path:
        """Run one download attempt: stage, fetch, verify, install.

        The caller releases ``staged`` whatever the outcome.
        """
        staged.open()
        with staged.file() as temp_file:
            # Keep incomplete model bytes private even on a platform whose
            # temporary-file helper inherits a permissive mode.  The final
            # cache-entry verifier applies the same policy after the atomic
            # rename.
            os.fchmod(temp_file.fileno(), 0o600)
            total_bytes = self._fetch_into(temp_file, staged, manifest)
            # Do not expose a verified cache entry until the model bytes have
            # reached stable storage.  A restart during installation must
            # leave the temporary file pending, not a truncated model that
            # later looks cacheable.
            temp_file.flush()
            os.fsync(temp_file.fileno())
            if staged.resumable and total_bytes != NOMIC_Q8_MODEL_BYTES:
                raise ModelDownloadError("Model download interrupted before all bytes arrived.")

        actual_sha256 = staged.sha256()
        if actual_sha256 != manifest.sha256:
            staged.discard()
            raise ModelDownloadError(
                f"SHA256 verification failed for {manifest.model_name}: "
                f"expected {manifest.sha256}, got {actual_sha256}"
            )
        logger.info("SHA256 verification passed for downloaded model %s.", manifest.model_name)
        staged.install(target_path)
        # Validate the installed entry, not just the temporary download.  The
        # atomic rename normally preserves the private regular-file contract,
        # but do not return a cache path if that assumption is broken by
        # filesystem behaviour or a concurrent local mutation.
        self._require_private_model_directory()
        if not self._is_verified_private_cache_file(target_path, manifest.sha256):
            try:
                target_path.unlink()
            except OSError:
                pass
            raise ModelDownloadError(
                f"Installed model {manifest.model_name} failed private cache verification."
            )
        self._sync_model_directory()
        with self._state_lock:
            self._model_states[manifest.model_name] = ModelState.READY
        return target_path

    def _fetch_into(self, temp_file, staged: _StagedEntry, manifest: ModelManifest) -> int:
        """Write the asset's bytes into the staged file and return its size.

        A resumable entry continues after its staged bytes through the range
        fetcher, and starts over when the server ignores the range.  A chunk
        that is not bytes, or one that would exceed the pinned size, discards
        the entry and fails the attempt before anything of it is written.
        """
        total_bytes = temp_file.seek(0, os.SEEK_END) if staged.resumable else 0
        last_reported = 0
        if self._range_fetcher is not None and total_bytes < NOMIC_Q8_MODEL_BYTES:
            chunks = iter(self._range_fetcher(manifest.r2_url, total_bytes))
            try:
                first = next(chunks, b"")
            except RangeNotHonored:
                temp_file.seek(0)
                temp_file.truncate()
                total_bytes = 0
                chunks = iter(self._range_fetcher(manifest.r2_url, 0))
                first = next(chunks, b"")
            chunks = chain((first,), chunks)
        else:
            chunks = () if staged.resumable else self._chunk_fetcher(manifest.r2_url)
        for chunk in chunks:
            # Never let a malformed fetcher write decoded text into a
            # temporary model cache file.
            if not isinstance(chunk, bytes):
                staged.discard()
                raise ModelDownloadError(
                    "Model download yielded a non-bytes chunk; expected binary data."
                )
            if chunk:
                next_total = total_bytes + len(chunk)
                # The catalog pins the exact byte size of the only supported
                # asset.  Refuse an oversized stream before writing its excess
                # bytes so a bad R2 response cannot exhaust app-support
                # storage before the final SHA256 check.
                if next_total > NOMIC_Q8_MODEL_BYTES:
                    staged.discard()
                    raise ModelDownloadError(
                        f"Model download for {manifest.model_name} exceeds the pinned "
                        f"size of {NOMIC_Q8_MODEL_BYTES} bytes."
                    )
                temp_file.write(chunk)
                total_bytes = next_total
                # Log progress every 10 MB
                if total_bytes - last_reported >= 10 * 1024 * 1024:
                    logger.info(
                        "Downloaded %.1f MB of %s",
                        total_bytes / (1024 * 1024),
                        manifest.model_name,
                    )
                    last_reported = total_bytes
        if total_bytes > 0:
            logger.info(
                "Finished downloading %s (total: %.1f MB)",
                manifest.model_name,
                total_bytes / (1024 * 1024),
            )
        return total_bytes

    @staticmethod
    def _log_retry(attempt: int, error: Exception, backoff: float) -> None:
        if isinstance(error, urllib.error.HTTPError):
            logger.warning(
                "Attempt %d to download model failed with HTTP status %s (%s): %s. Retrying in %.2f seconds...",
                attempt,
                error.code,
                error.reason,
                error,
                backoff,
            )
        else:
            logger.warning(
                "Attempt %d to download model failed: %s. Retrying in %.2f seconds...",
                attempt,
                error,
                backoff,
            )

    def _sync_model_directory(self) -> None:
        """Make the atomic cache-entry rename durable when the platform permits it."""
        try:
            # The constructor rejects a symlinked cache directory, but keep
            # this post-install durability step from following one introduced
            # later.  Otherwise the directory fsync could operate outside app
            # support after the verified file has been installed.
            open_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            open_flags |= getattr(os, "O_NOFOLLOW", 0)
            directory_fd = os.open(self.model_dir, open_flags)
        except OSError as sync_err:
            logger.warning("Could not open model cache directory for sync: %s", sync_err)
            return
        try:
            os.fsync(directory_fd)
        except OSError as sync_err:
            logger.warning("Could not sync model cache directory after install: %s", sync_err)
        finally:
            try:
                os.close(directory_fd)
            except OSError as close_err:
                # Durability is already best-effort on platforms that reject a
                # directory fsync.  A close failure must not turn an otherwise
                # verified, atomically-installed model into a failed download.
                logger.warning("Could not close model cache directory after sync: %s", close_err)

    @staticmethod
    def _fetch_url_chunks(
        url: str, offset: int = 0, *, transport: ModelAssetTransport | None = None
    ) -> Iterable[bytes]:
        if transport is None and hermetic_transport_blocked():
            raise ModelDownloadError(
                f"Hermetic test mode is active via EXEGESIS_HERMETIC_TESTS; "
                f"cannot download model from remote R2 storage URL: {url}"
            )

        timeout = read_env_number(
            "EXEGESIS_RAG_DOWNLOAD_TIMEOUT", MODEL_ASSET_TIMEOUT_SECONDS, log=logger, exclusive_minimum=True
        )
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/octet-stream",
                "User-Agent": EXEGESIS_MODEL_ASSET_USER_AGENT,
                "Accept-Encoding": "identity",
                **({"Range": f"bytes={offset}-"} if offset else {}),
            },
        )
        opening = open_model_asset if transport is None else transport
        with opening(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if offset and status == 200:
                raise RangeNotHonored("Server ignored the requested range")
            if status != (206 if offset else 200):
                raise ModelDownloadError(f"Unexpected HTTP status code: {status}")
            if offset and response.getheader("Content-Range") != f"bytes {offset}-{NOMIC_Q8_MODEL_BYTES - 1}/{NOMIC_Q8_MODEL_BYTES}":
                raise ModelDownloadError("Invalid model download Content-Range")
            if response.getheader("Content-Encoding") not in (None, "identity"):
                raise ModelDownloadError("Encoded model download cannot be safely resumed")
            content_length = response.getheader("Content-Length")
            if content_length:
                try:
                    logger.info("Starting download of %s (size: %.1f MB)", url, int(content_length) / (1024 * 1024))
                except Exception:
                    pass
            # ``read`` waits until the whole requested size has arrived, each
            # socket read with its own timeout; ``read1`` returns what one
            # socket read delivered, so progress and cancel checks between
            # chunks keep pace with a slow link.  Injected test responses that
            # are not real HTTP responses keep the plain ``read``.
            read = response.read1 if isinstance(response, http.client.HTTPResponse) else response.read
            deadline = _monotonic() + MODEL_TRANSFER_DEADLINE_SECONDS
            while True:
                chunk = read(_TRANSFER_READ_BYTES)
                if not chunk:
                    break
                yield chunk
                if _monotonic() > deadline:
                    raise ModelDownloadError(
                        f"Model download exceeded its overall deadline of {MODEL_TRANSFER_DEADLINE_SECONDS} seconds."
                    )
