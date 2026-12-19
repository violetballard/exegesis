from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from .env_settings import read_env_number
from .model_verification import open_verified_private_model
from .path_checks import _is_reg_mode, _is_symlink_or_unknown
from .verified_file import _snapshots_match, hash_open_regular_file, open_no_follow
from .manifest import (
    NOMIC_DOCUMENT_PREFIX,
    NOMIC_EMBEDDING_DIMENSION,
    NOMIC_Q8_MODEL_NAME,
    NOMIC_Q8_SHA256,
    NOMIC_QUERY_PREFIX,
)

logger = logging.getLogger(__name__)


DISALLOWED_ROOTS = {
    Path("/"),
    Path("/private"),
    Path("/tmp"),
    Path("/private/tmp"),
    Path("/var"),
    Path("/private/var"),
    Path("/usr"),
    Path("/etc"),
    Path("/private/etc"),
    Path("/bin"),
    Path("/private/bin"),
    Path("/sbin"),
    Path("/private/sbin"),
}


def _is_allowed_trusted_root(path: Path) -> bool:
    try:
        resolved = path.resolve()
        if resolved in DISALLOWED_ROOTS:
            return False
        if len(resolved.parts) <= 1 or resolved == resolved.parent:
            return False
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _get_trusted_extension_roots(project_root: Path | None = None) -> list[Path]:
    """Return resolved trusted root directories for extension discovery."""
    if project_root is None:
        project_root = Path(__file__).resolve().parents[4]
    roots: list[Path] = []
    bundled = _bundled_extension_directory()
    if bundled is not None:
        roots.append(bundled)
    try:
        r_proj = project_root.resolve()
        if _is_allowed_trusted_root(r_proj):
            roots.append(r_proj)
        for parent in [r_proj] + list(r_proj.parents[:4]):
            v = parent / ".venv"
            try:
                r_v = v.resolve()
                if _is_allowed_trusted_root(r_v):
                    roots.append(r_v)
            except (OSError, RuntimeError):
                pass
    except (OSError, RuntimeError) as err:
        logger.warning("Could not resolve project_root for trusted roots: %s", err)

    try:
        from exegesis_engine.rag.downloader import default_app_support_dir
        app_support = default_app_support_dir().resolve()
        if _is_allowed_trusted_root(app_support):
            roots.append(app_support)
    except (OSError, RuntimeError, ValueError, ImportError) as err:
        logger.debug("Could not resolve default_app_support_dir for trusted roots: %s", err)

    for p in (getattr(sys, "prefix", None), getattr(sys, "base_prefix", None)):
        if p:
            try:
                r_p = Path(p).resolve()
                if _is_allowed_trusted_root(r_p):
                    roots.append(r_p)
            except (OSError, RuntimeError):
                pass
    if getattr(sys, "executable", None):
        try:
            r_exe = Path(sys.executable).parent.resolve()
            if _is_allowed_trusted_root(r_exe):
                roots.append(r_exe)
        except (OSError, RuntimeError):
            pass

    return roots


def _is_regular_extension_file(path: Path, trusted_roots: list[Path] | None = None) -> bool:
    """Return whether ``path`` is a loadable extension without following invalid link components.

    Loading SQLite extensions executes native code. A symlinked extension or parent directory
    can be swapped after discovery, so only accept a regular directory entry residing within
    trusted roots without any parent symlinks.
    """
    try:
        raw_path = str(path)
        if "\x00" in raw_path or not raw_path.strip():
            return False

        # Lexical validation: reject path traversal components
        if ".." in path.parts:
            return False

        # Check basic file properties: must exist, be a regular file, and not be a symlink itself
        if not path.is_file() or _is_symlink_or_unknown(path):
            return False

        if trusted_roots is None:
            trusted_roots = _get_trusted_extension_roots()

        # Check for non-system symlinks in the parent chain of path
        for parent in path.parents:
            if _is_symlink_or_unknown(parent):
                try:
                    r_parent = parent.resolve()
                    if str(r_parent) in ("/private/tmp", "/private/var", "/private/etc", "/private"):
                        continue
                except (OSError, ValueError, TypeError):
                    pass
                return False

        # Containment within trusted roots. resolve() has already removed every
        # link from resolved_path, so its components need no second link test.
        resolved_path = path.resolve()
        for root in trusted_roots:
            try:
                r_root = root.resolve()
                if _is_allowed_trusted_root(r_root) and resolved_path.is_relative_to(r_root):
                    return True
            except (OSError, ValueError, TypeError):
                continue
        return False
    except (OSError, ValueError, TypeError):
        return False


def _normalize_path_input(value: str | Path, *, name: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, Path)):
        raise TypeError(f"{name} must be a string or Path, got {type(value).__name__}")
    normalized = str(value)
    if "\x00" in normalized:
        raise ValueError(f"{name} cannot contain null bytes")
    if not normalized.strip():
        raise ValueError(f"{name} cannot be empty or whitespace-only")
    return normalized


def resolve_extension_path(
    cached_path: Path | None,
    failed: bool,
    finder_fn: Callable[[], Path | None],
) -> tuple[Path | None, bool]:
    """Resolve or reuse an extension path.

    - If a previous load failed (`failed=True`) and the cached path is None or no longer
      exists, re-attempt discovery. If finder finds a valid file path that differs from
      the cached path, reset `failed=False`.
    - If no path is cached or cached path no longer exists, call finder.
    - If cached path exists as a file and load did not fail, reuse it.
    """
    if failed:
        if cached_path is None or not cached_path.is_file():
            new_path = finder_fn()
            if new_path is not None and new_path.is_file():
                failed = False
            cached_path = new_path
        return cached_path, failed

    if cached_path is None or not cached_path.is_file():
        new_path = finder_fn()
        cached_path = new_path

    return cached_path, failed


def _bundled_extension_directory() -> Path | None:
    for parent in Path(__file__).resolve().parents:
        if parent.name == "Contents" and parent.parent.suffix == ".app":
            return parent / "Resources" / "extensions"
    return None


bundled_extension_directory = _bundled_extension_directory
get_trusted_extension_roots = _get_trusted_extension_roots
is_allowed_trusted_root = _is_allowed_trusted_root
is_regular_extension_file = _is_regular_extension_file


def _descriptor_alias(descriptor: int, verified: os.stat_result) -> str | None:
    """Return a path that opens ``descriptor`` itself instead of looking the name up again.

    On macOS opening ``/dev/fd/N`` duplicates descriptor N, and on Linux
    ``/proc/self/fd/N`` reopens the inode N refers to, so a native loader given
    the alias parses the file that was verified even if the name is renamed,
    replaced or swapped and restored in between. Returns None where the
    platform has no such alias or the alias does not lead to the verified
    regular file; the caller then falls back to the name.

    The alias is opened and that descriptor is compared (device, inode and
    size), so the check describes the file the alias actually opens rather
    than whatever a ``stat`` of the alias path reports for the alias itself.
    """
    if sys.platform == "darwin":
        alias = f"/dev/fd/{descriptor}"
    elif sys.platform.startswith("linux"):
        alias = f"/proc/self/fd/{descriptor}"
    else:
        return None
    try:
        aliased_descriptor = os.open(alias, os.O_RDONLY)
    except (OSError, ValueError):
        return None
    try:
        aliased = os.fstat(aliased_descriptor)
    except OSError:
        return None
    finally:
        os.close(aliased_descriptor)
    if not _is_reg_mode(getattr(aliased, "st_mode", None)):
        return None
    if (aliased.st_dev, aliased.st_ino, aliased.st_size) != (verified.st_dev, verified.st_ino, verified.st_size):
        return None
    # A duplicated descriptor shares its file offset, which hashing left at the end.
    os.lseek(descriptor, 0, os.SEEK_SET)
    return alias


def _verify_bundled_extension(descriptor: int, bundle: Path, expected_metadata: os.stat_result) -> None:
    """Verify the already-open extension against the shipped manifest."""
    try:
        expected = json.loads((bundle / "manifest.json").read_text()).get("lembed0.dylib")
    except (OSError, ValueError) as err:
        raise ValueError(f"bundled sqlite-lembed manifest is unreadable: {err}") from err
    if not isinstance(expected, str) or not expected:
        raise ValueError("bundled sqlite-lembed manifest has no extension digest")
    digest, _ = hash_open_regular_file(descriptor, expected_metadata=expected_metadata)
    if digest != expected:
        raise ValueError("bundled sqlite-lembed extension does not match the bundle manifest digest")


# SQLite tries sqlite3_extension_init by default, then a name derived from
# the filename. A descriptor alias cannot supply the lembed filename.
_LEMBED_ENTRYPOINT = "sqlite3_lembed_init"


def find_sqlite_lembed_extension_path(project_root: Path | None = None, *, report_missing: bool = True) -> Path | None:
    """Find the sqlite-lembed extension: the manifest-verified bundled copy in an app bundle,
    nothing in release mode, otherwise SQLITE_LEMBED_PATH or the development build locations.

    ``report_missing=False`` logs an unresolved search, or a ``SQLITE_LEMBED_PATH`` that names
    no usable file, at debug level instead of as a warning.
    """
    report = logger.warning if report_missing else logger.debug
    bundled = _bundled_extension_directory()
    if bundled is not None:
        candidate = bundled / "lembed0.dylib"
        try:
            manifest = json.loads((bundled / "manifest.json").read_text())
            if (_is_regular_extension_file(candidate, trusted_roots=[bundled])
                    and hashlib.sha256(candidate.read_bytes()).hexdigest() == manifest.get("lembed0.dylib")):
                return candidate
        except (OSError, ValueError):
            pass
        return None
    if os.environ.get("EXEGESIS_TEXTUAL_RELEASE_MODE") == "1":
        return None
    trusted_roots = _get_trusted_extension_roots(project_root)
    # 1. Check environment variable
    env_path = os.environ.get("SQLITE_LEMBED_PATH")
    if env_path is not None:
        env_path = env_path.strip()
    if env_path:
        if "\x00" in env_path:
            report("SQLITE_LEMBED_PATH contains null bytes")
            return None
        p = Path(env_path)
        if _is_regular_extension_file(p, trusted_roots=trusted_roots):
            logger.info("Using sqlite-lembed path from SQLITE_LEMBED_PATH: %s", p)
            return p.resolve()
        report("SQLITE_LEMBED_PATH is set to %s, but the path is not a file or does not exist under a trusted root", env_path)
        return None

    # 2. Check relative to project root with Metal overlay precedence (ROADMAP.md, M5A sqlite-lembed build overlay)
    if project_root is None:
        project_root = Path(__file__).resolve().parents[4]

    search_dirs: list[Path] = [
        project_root / ".codex" / "build" / "sqlite-lembed-metal" / "dist",
        project_root / ".codex" / "build" / "sqlite-lembed-metal" / "build",
        project_root / ".codex" / "build" / "sqlite-lembed-metal",
        project_root / ".codex" / "build" / "sqlite-lembed",
    ]

    try:
        from exegesis_engine.rag.downloader import default_app_support_dir
        app_support = default_app_support_dir()
        search_dirs.append(app_support / "extensions")
    except (OSError, RuntimeError, ValueError, ImportError) as err:
        logger.debug("Could not resolve default_app_support_dir: %s", err)

    extensions = [
        "lembed0.dylib",
        "lembed0.so",
        "sqlite_lembed.dylib",
        "sqlite_lembed.so",
    ]
    bounded_patterns = [
        "build/lembed0.*",
        "build/sqlite_lembed.*",
        "build/*/lembed0.*",
        "build/*/sqlite_lembed.*",
        "build/*/*/lembed0.*",
        "build/*/*/sqlite_lembed.*",
        "build-*/lembed0.*",
        "build-*/sqlite_lembed.*",
        "build-*/*/lembed0.*",
        "build-*/*/sqlite_lembed.*",
        "build-*/*/*/lembed0.*",
        "build-*/*/*/sqlite_lembed.*",
        "Release/lembed0.*",
        "Release/sqlite_lembed.*",
        "Debug/lembed0.*",
        "Debug/sqlite_lembed.*",
        "dist/lembed0.*",
        "dist/sqlite_lembed.*",
        "dist/*/lembed0.*",
        "dist/*/sqlite_lembed.*",
    ]
    searched_paths = []
    for sdir in search_dirs:
        if sdir.exists():
            for ext in extensions:
                p = sdir / ext
                searched_paths.append(p)
                if _is_regular_extension_file(p, trusted_roots=trusted_roots):
                    logger.debug("Found sqlite-lembed extension at direct match: %s", p)
                    return p.resolve()
            for pat in bounded_patterns:
                searched_paths.append(sdir / pat)
                for p in sorted(sdir.glob(pat)):
                    if _is_regular_extension_file(p, trusted_roots=trusted_roots) and p.suffix in (".dylib", ".so"):
                        logger.debug("Found sqlite-lembed extension via bounded search: %s", p)
                        return p.resolve()
        else:
            searched_paths.append(sdir)

    searched_summary = [str(p) for p in searched_paths[:20]]
    if len(searched_paths) > 20:
        searched_summary.append(f"... and {len(searched_paths) - 20} more")

    report(
        "sqlite-lembed extension dylib/so/dll was not resolved in search directories (max search depth: 4 levels): %s (searched paths: %s)",
        [str(d) for d in search_dirs],
        searched_summary,
    )
    return None



class SqliteLembedEmbeddingProvider:
    """Always-local embedding provider using the GPU-capable sqlite-lembed built overlay.

    This provider interacts with the built sqlite-lembed Metal extension to run local GGUF
    embeddings (specifically nomic-embed-text-v1.5.Q8_0.gguf) with GPU acceleration on Apple
    Silicon. Inside a packaged app it loads only the bundled
    `Contents/Resources/extensions/lembed0.dylib`, and only when its SHA-256 matches the
    bundled `manifest.json`; it never falls back to a development build there, and with
    `EXEGESIS_TEXTUAL_RELEASE_MODE=1` outside a bundle it finds no extension. In
    development runs it uses `SQLITE_LEMBED_PATH` or the custom-built extension under
    `.codex/build/sqlite-lembed-metal/` (see `find_sqlite_lembed_extension_path`).

    Note: Once extension loading fails (`conn.load_extension` raises an exception), the failure
    is flagged as sticky (`_resolved_extension_failed = True`) until `reset_extension_cache()` is called
    or the process restarts. Recovery from an explicit binary load failure is restart-only by design
    unless `reset_extension_cache()` is invoked.
    """

    def __init__(
        self,
        extension_path: str | Path | None = None,
        *,
        gpu_layers: int | None = None,
        n_ctx: int | None = None,
        project_root: str | Path | None = None,
        document_passage_sink: Callable | None = None,
    ) -> None:
        if document_passage_sink is not None and not callable(document_passage_sink):
            raise TypeError("document_passage_sink must be callable or None")
        self._document_passage_sink = document_passage_sink
        if extension_path is not None:
            if not isinstance(extension_path, (str, Path)):
                raise TypeError("extension_path must be a string, Path, or None")
            extension_path = _normalize_path_input(extension_path, name="extension_path")
        if project_root is not None:
            if not isinstance(project_root, (str, Path)):
                raise TypeError("project_root must be a string, Path, or None")
            project_root = Path(_normalize_path_input(project_root, name="project_root"))
        if gpu_layers is not None:
            if isinstance(gpu_layers, bool) or not isinstance(gpu_layers, int):
                raise TypeError("gpu_layers must be an integer or None")
            if gpu_layers < 0:
                raise ValueError("gpu_layers must be non-negative")
        if n_ctx is not None:
            if isinstance(n_ctx, bool) or not isinstance(n_ctx, int):
                raise TypeError("n_ctx must be an integer or None")
            if n_ctx <= 0:
                raise ValueError("n_ctx must be positive")
        self._extension_path = extension_path
        self._project_root = project_root
        # Threading contract: the connection, the resolved extension path and the failure flag
        # are read and written only while holding self._lock (embedding, reset_extension_cache,
        # close), so calls on one instance from several threads are serialized.
        self._resolved_extension_path: Path | None = None
        self._resolved_extension_failed: bool = False
        self._missing_extension_reported = False
        # Track custom GPU layers and context size configuration
        self._gpu_layers = gpu_layers
        self._n_ctx = n_ctx
        self._conn: sqlite3.Connection | None = None
        self._current_model_path: str | None = None
        self._embedding_token_limit = 512
        self._lock = threading.Lock()
        # Set by ``interrupt`` without taking ``_lock`` (an embedding call
        # holds it throughout) and cleared by ``close``.
        self._interrupt_requested = threading.Event()

    def interrupt(self) -> None:
        """Stop the embedding call in progress, and every later one, until ``close``.

        The owner calls this when it starts to shut down, so it need not wait
        for every window of a long document. The call raises
        ``InterruptedError`` before its next native tokenizer or embedding
        call; one native call already running finishes first, because the
        native code cannot be stopped part way. No vector is returned and the
        passage sink is not called. The loaded model is kept until ``close``,
        which also clears the request, so a closed provider can be used again
        as before. Safe to call from any thread at any time.
        """
        self._interrupt_requested.set()

    def _raise_if_interrupted(self) -> None:
        requested = getattr(self, "_interrupt_requested", None)
        if requested is not None and requested.is_set():
            raise InterruptedError("embedding was interrupted because its owner is closing")

    def reset_extension_cache(self) -> None:
        """Reset cached extension path and failure flag to allow re-resolution/re-attempt."""
        lock = getattr(self, "_lock", None)
        if lock is not None:
            with lock:
                self._resolved_extension_path = None
                self._resolved_extension_failed = False
        else:
            self._resolved_extension_path = None
            self._resolved_extension_failed = False

    def close(self) -> None:
        lock = getattr(self, "_lock", None)
        if lock is not None:
            with lock:
                self._close_conn()
                self._clear_interrupt()
        else:
            self._close_conn()
            self._clear_interrupt()

    def _clear_interrupt(self) -> None:
        # Called by ``close`` only, never when a model switch closes the
        # connection inside an embedding call, so an interrupt requested
        # during that call is not lost.
        requested = getattr(self, "_interrupt_requested", None)
        if requested is not None:
            requested.clear()

    def _close_conn(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        self._reset_connection_state()

    def _reset_connection_state(self) -> None:
        self._conn = None
        self._current_model_path = None
        self._embedding_token_limit = 512

    def __enter__(self) -> SqliteLembedEmbeddingProvider:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object | None,
    ) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


    def _open_verified_model(self, model_path: str) -> int:
        """Keep the verified private model descriptor open for native registration."""
        return open_verified_private_model(model_path, NOMIC_Q8_SHA256)

    def _find_extension(self) -> Path | None:
        # Report a missing extension once per provider rather than on every embedding call.
        path = find_sqlite_lembed_extension_path(
            getattr(self, "_project_root", None),
            report_missing=not getattr(self, "_missing_extension_reported", False),
        )
        self._missing_extension_reported = path is None
        return path

    def _require_regular_extension(self, path: Path, bundle: Path | None) -> os.stat_result:
        if bundle is not None:
            roots = [bundle] if path.absolute() == bundle / "lembed0.dylib" else []
        elif os.environ.get("EXEGESIS_TEXTUAL_RELEASE_MODE") == "1":
            roots = []
        else:
            roots = _get_trusted_extension_roots(self._project_root)
        try:
            metadata = os.lstat(path)
        except OSError:
            metadata = None
        if (
            metadata is None
            or not _is_reg_mode(metadata.st_mode)
            or not _is_regular_extension_file(path, trusted_roots=roots)
        ):
            if self._extension_path is None:
                self._resolved_extension_failed = True
            raise ValueError(f"sqlite-lembed extension must be a regular non-symlink file under a trusted root: {path}")
        return metadata

    def _extension_for_load(self, bundle: Path | None) -> tuple[Path, os.stat_result]:
        """Check the explicit or cached extension and capture the file to open."""
        ext_path = self._extension_path
        if ext_path is None:
            self._resolved_extension_path, self._resolved_extension_failed = resolve_extension_path(
                self._resolved_extension_path,
                getattr(self, "_resolved_extension_failed", False),
                self._find_extension,
            )
            if self._resolved_extension_failed:
                raise RuntimeError("sqlite-lembed extension dylib/so/dll failed to load previously")
            if self._resolved_extension_path is None:
                raise RuntimeError("sqlite-lembed extension dylib/so/dll not found")
            ext_path = self._resolved_extension_path
        path = Path(ext_path).absolute()
        return path, self._require_regular_extension(path, bundle)

    @staticmethod
    def _check_model_file(model_path: str) -> None:
        if Path(model_path).name != NOMIC_Q8_MODEL_NAME:
            raise ValueError(f"M5A RAG indexing only supports {NOMIC_Q8_MODEL_NAME}")
        if not Path(model_path).is_file():
            raise ValueError(f"model file not found at path: {model_path}")
        try:
            if Path(model_path).stat().st_size == 0:
                raise ValueError(f"model file at path {model_path} is empty (0 bytes)")
        except OSError as stat_err:
            logger.warning("Could not read model file metadata at path %s before sqlite-lembed load: %s", model_path, stat_err)

    def _get_connection(self, model_path: str) -> sqlite3.Connection:
        model_path = _normalize_path_input(model_path, name="model_path")

        if self._conn is not None and self._current_model_path == model_path:
            return self._conn

        if self._conn is not None:
            self._close_conn()

        bundle = _bundled_extension_directory()
        ext_path, extension_stat = self._extension_for_load(bundle)
        self._check_model_file(model_path)

        model_descriptor = self._open_verified_model(model_path)
        try:
            verified_stat = os.fstat(model_descriptor)
            logger.info("Initializing sqlite-lembed in-memory SQLite database connection with extension: %s", ext_path)
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(":memory:", check_same_thread=False)
                self._load_extension(conn, ext_path, extension_stat, bundle)
                n_ctx = self._register_model(conn, model_path, model_descriptor, verified_stat)
            except Exception as exc:
                logger.error("Failed to load sqlite-lembed extension or register model: %s", exc, exc_info=True)
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                raise RuntimeError(f"failed to load sqlite-lembed or model: {exc}") from exc
        finally:
            try:
                os.close(model_descriptor)
            except OSError:
                pass

        self._conn = conn
        self._current_model_path = model_path
        self._embedding_token_limit = min(512, n_ctx)
        return conn

    def _load_extension(
        self, conn: sqlite3.Connection, path: Path, expected: os.stat_result, bundle: Path | None,
    ) -> None:
        start_time = time.perf_counter()
        descriptor: int | None = None
        try:
            current = self._require_regular_extension(path, bundle)
            descriptor = open_no_follow(path)
            verified = os.fstat(descriptor)
            if (
                not _is_reg_mode(verified.st_mode)
                or not _snapshots_match(verified, expected)
                or not _snapshots_match(verified, current)
            ):
                raise ValueError(f"sqlite-lembed extension at {path} changed before loading")
            if bundle is not None:
                _verify_bundled_extension(descriptor, bundle, verified)
            conn.enable_load_extension(True)
            try:
                self._load_verified_extension(conn, path, descriptor, verified, bundle)
            finally:
                conn.enable_load_extension(False)
        except Exception:
            if self._extension_path is None:
                self._resolved_extension_failed = True
            raise
        finally:
            if descriptor is not None:
                os.close(descriptor)
        if self._extension_path is None:
            self._resolved_extension_failed = False

        try:
            version = conn.execute("select lembed_version()").fetchone()[0]
            logger.info(
                "sqlite-lembed extension loaded successfully in %.3f seconds (version: %s).",
                time.perf_counter() - start_time,
                version,
            )
        except Exception:
            logger.info("sqlite-lembed extension loaded successfully in %.3f seconds.", time.perf_counter() - start_time)

    def _load_verified_extension(
        self, conn: sqlite3.Connection, path: Path, descriptor: int, verified: os.stat_result, bundle: Path | None,
    ) -> None:
        """Use the verified descriptor when the platform's SQLite loader accepts it."""
        if not _snapshots_match(verified, os.fstat(descriptor)):
            raise ValueError(f"sqlite-lembed extension at {path} changed before loading")
        alias = _descriptor_alias(descriptor, verified) if sys.version_info >= (3, 12) else None
        if alias is None:
            logger.debug("No descriptor alias for the verified sqlite-lembed extension; loading it by name")
        else:
            try:
                conn.load_extension(alias, entrypoint=_LEMBED_ENTRYPOINT)
            except sqlite3.OperationalError as err:
                logger.warning(
                    "The verified sqlite-lembed extension could not be loaded through its descriptor (%s); loading it by name",
                    err,
                )
            else:
                loaded = os.lstat(path)
                if (loaded.st_dev, loaded.st_ino) != (verified.st_dev, verified.st_ino):
                    raise ValueError(f"sqlite-lembed extension at {path} changed or was replaced during loading")
                return

        # Some native loaders need the real filename. Reapply root and link
        # checks and compare the verified snapshot on either side of the call.
        if not _snapshots_match(verified, self._require_regular_extension(path, bundle)):
            raise ValueError(f"sqlite-lembed extension at {path} changed before loading")
        conn.load_extension(str(path))
        if not _snapshots_match(verified, self._require_regular_extension(path, bundle)):
            raise ValueError(f"sqlite-lembed extension at {path} changed or was replaced during loading")

    def _register_model(
        self, conn: sqlite3.Connection, model_path: str, model_descriptor: int, verified_stat: os.stat_result
    ) -> int:
        """Register the verified model and return the context size it was registered with."""
        gpu_layers = self._gpu_layers if self._gpu_layers is not None else int(
            read_env_number("SQLITE_LEMBED_GPU_LAYERS", 99, log=logger, minimum=0, integer=True)
        )
        n_ctx = self._n_ctx if self._n_ctx is not None else int(
            read_env_number("SQLITE_LEMBED_N_CTX", 8192, log=logger, minimum=1, integer=True)
        )
        native_model_path = _descriptor_alias(model_descriptor, verified_stat)
        if native_model_path is None:
            logger.debug("No descriptor alias for the verified model; registering it by name")
            native_model_path = model_path

        conn.execute(
            """
            INSERT INTO temp.lembed_models(name, model, model_options, context_options)
            VALUES (
              'nomic-q8',
              lembed_model_from_file(?),
              lembed_model_options('n_gpu_layers', ?),
              lembed_context_options('n_ctx', ?, 'rope_scaling_type', 'yarn', 'rope_freq_scale', 0.75)
            )
            """,
            [native_model_path, gpu_layers, n_ctx],
        )
        # The name must still refer to the verified inode after registration.
        try:
            post_stat = os.lstat(model_path)
        except OSError as stat_err:
            raise ValueError(f"failed to re-verify model file metadata at {model_path} after registration: {stat_err}") from stat_err
        if (post_stat.st_dev, post_stat.st_ino) != (verified_stat.st_dev, verified_stat.st_ino):
            raise ValueError(f"model file at {model_path} changed or was replaced during registration")

        logger.info("Nomic Q8 model registered in sqlite-lembed from %s (n_gpu_layers=%d, n_ctx=%d)", model_path, gpu_layers, n_ctx)
        return n_ctx

    def embed_document(self, prefixed_text: str, *, model_path: str | Path) -> list[float]:
        return self._embed_text(prefixed_text, model_path=model_path, prefix=NOMIC_DOCUMENT_PREFIX, kind="document")

    def embed_query(self, prefixed_text: str, *, model_path: str | Path) -> list[float]:
        return self._embed_text(prefixed_text, model_path=model_path, prefix=NOMIC_QUERY_PREFIX, kind="query")

    def _token_windows(self, conn, text: str, prefix: str) -> list[tuple[str, int]]:
        pending = [text[len(prefix) + 1:]]
        windows = []
        while pending:
            self._raise_if_interrupted()
            body = pending.pop()
            payload = f"{prefix} {body}"
            if len(body) >= 2 and _has_more_words_than(body, self._embedding_token_limit):
                # Cannot fit, so split without a tokenizer pass over the whole piece.
                # The cut depends only on the text, so the windows are unchanged.
                pending.extend(_split_body(body)[::-1])
                continue
            row = conn.execute("SELECT lembed_tokenize_json('nomic-q8', ?)", [payload]).fetchone()
            tokens = json.loads(row[0]) if row and row[0] is not None else None
            if not isinstance(tokens, list) or not tokens or any(type(token) is not int for token in tokens):
                raise ValueError("lembed tokenizer returned invalid tokens")
            if len(tokens) <= self._embedding_token_limit:
                windows.append((payload, len(tokens)))
                continue
            if len(body) < 2:
                raise ValueError("Nomic prefix and input cannot fit the native embedding batch")
            pending.extend(_split_body(body)[::-1])
        return windows

    @staticmethod
    def _native_vector(conn, text: str) -> list[float]:
        row = conn.execute("SELECT lembed('nomic-q8', ?)", [text]).fetchone()
        if row is None or row[0] is None:
            raise ValueError("lembed returned empty/null embedding")
        blob = row[0]
        if len(blob) != NOMIC_EMBEDDING_DIMENSION * 4:
            raise ValueError(f"lembed returned an invalid embedding dimension; expected {NOMIC_EMBEDDING_DIMENSION}")
        result = list(struct.unpack(f"{NOMIC_EMBEDDING_DIMENSION}f", blob))
        if not all(math.isfinite(value) for value in result):
            raise ValueError("lembed returned non-finite embedding values")
        return result

    def _embed_text(self, prefixed_text: str, *, model_path: str | Path, prefix: str, kind: str) -> list[float]:
        if not isinstance(model_path, (str, Path)):
            raise TypeError(f"model_path must be a string or Path, got {type(model_path).__name__}")
        model_path = _normalize_path_input(model_path, name="model_path")
        _validate_prefixed_text(prefixed_text, expected_prefix=prefix, kind=kind)
        with self._lock:
            # Checked before the model is verified and loaded, then before
            # every native tokenizer and embedding call (see ``interrupt``).
            self._raise_if_interrupted()
            conn = self._get_connection(model_path)
            start_time = time.perf_counter()
            try:
                windows = self._token_windows(conn, prefixed_text, prefix)
                weighted = []
                for text, weight in windows:
                    self._raise_if_interrupted()
                    weighted.append((self._native_vector(conn, text), weight))
            except InterruptedError:
                # Raised between native calls, so the connection is idle and
                # the loaded model stays usable until ``close``.
                raise
            except Exception as exc:
                # Only a failure inside the native tokenizer or embedder discards the
                # loaded model; the next call then verifies and loads it again.
                try:
                    conn.close()
                except Exception:
                    pass
                self._reset_connection_state()
                raise RuntimeError(f"failed to generate {kind} embedding: {exc}") from exc
            try:
                sink = getattr(self, "_document_passage_sink", None)
                if kind == "document" and sink is not None:
                    sink(prefixed_text[len(prefix) + 1:], [
                        (text[len(prefix) + 1:], vector) for (text, _), (vector, _) in zip(windows, weighted)
                    ])
                if len(weighted) == 1:
                    return weighted[0][0]
                total = sum(weight for _, weight in weighted)
                pooled = [math.fsum(vector[i] * (weight / total) for vector, weight in weighted) for i in range(NOMIC_EMBEDDING_DIMENSION)]
                norm = math.hypot(*pooled)
                if not math.isfinite(norm) or norm == 0:
                    raise ValueError("pooled embedding has invalid magnitude")
                logger.debug("Generated %s embedding in %.3f seconds across %d windows", kind, time.perf_counter() - start_time, len(windows))
                return [value / norm for value in pooled]
            except Exception as exc:
                # The passage sink and pooling run in Python; the loaded model stays usable.
                raise RuntimeError(f"failed to generate {kind} embedding: {exc}") from exc


_WORD_RUN = re.compile(r"[^ \t\n\r]+")


def _has_more_words_than(body: str, limit: int) -> bool:
    """Return whether ``body`` holds more than ``limit`` words that contain a letter or digit.

    The Nomic WordPiece tokenizer splits on whitespace (and further on
    punctuation) and turns every non-empty word into at least one token, an
    unknown word into one [UNK]. A run of non-space characters holding a
    letter or digit therefore costs at least one token, so a body with more
    such runs than ``limit`` cannot fit in ``limit`` tokens. Only space, tab,
    newline and carriage return separate runs here, which can merge words but
    never split one, so the count stays a lower bound. Stops counting at
    ``limit + 1``.
    """
    count = 0
    for match in _WORD_RUN.finditer(body):
        if any(character.isalnum() for character in match.group()):
            count += 1
            if count > limit:
                return True
    return False


def _split_body(body: str) -> tuple[str, str]:
    """Split ``body`` near its middle, preferring a newline, then a space, keeping every character."""
    midpoint = len(body) // 2
    cut = body.rfind("\n", midpoint // 2, midpoint + 1)
    if cut <= 0:
        cut = body.rfind(" ", midpoint // 2, midpoint + 1)
    if cut <= 0:
        cut = midpoint
    return body[:cut], body[cut:]


def _validate_prefixed_text(prefixed_text: str, *, expected_prefix: str, kind: str) -> None:
    if not isinstance(prefixed_text, str):
        raise TypeError(f"prefixed_text must be a string, got {type(prefixed_text).__name__}")
    if not isinstance(expected_prefix, str):
        raise TypeError(f"expected_prefix must be a string, got {type(expected_prefix).__name__}")
    if not isinstance(kind, str):
        raise TypeError(f"kind must be a string, got {type(kind).__name__}")
    if "\x00" in prefixed_text:
        raise ValueError(f"RAG {kind} embeddings text cannot contain null bytes")
    if not prefixed_text.startswith(f"{expected_prefix} "):
        raise ValueError(f"RAG {kind} embeddings require the {expected_prefix} Nomic prefix")
    body = prefixed_text[len(expected_prefix) + 1 :]
    if not body.strip():
        raise ValueError(f"RAG {kind} embeddings require non-empty text after the Nomic prefix")
