"""The pinned model file's private-cache checks, shared by the worker and the preparer.

``_verify_model_path`` accepts a model only as a direct, private, regular
entry of the downloader's app-support cache that the downloader itself
confirms.  The worker and the preparer reach it only through the model guard
in ``local_model``; ``index_worker`` re-exports ``_is_private_cache_entry``.
"""

from __future__ import annotations

import os
from pathlib import Path

from .manifest import ModelManifest
from .path_checks import _is_symlink_or_unknown
from .verified_file import _is_private_regular_metadata, _private_directory_problem, open_hashed_regular_file


def open_verified_private_model(model_path: str | Path, expected_sha256: str) -> int:
    """Open the private pinned model and return its verified descriptor."""
    try:
        hashed = open_hashed_regular_file(
            model_path, expected_metadata=os.lstat(model_path), private=True
        )
    except (OSError, ValueError) as err:
        raise ValueError(f"Failed to calculate SHA256 digest for model at {model_path}: {err}") from err
    if hashed.sha256 != expected_sha256:
        os.close(hashed.descriptor)
        raise ValueError(
            f"Model file at {model_path} has incorrect SHA256 digest. "
            f"Expected: {expected_sha256}, Got: {hashed.sha256}"
        )
    return hashed.descriptor


def _is_private_cache_entry(downloader: object, model_path: Path) -> bool:
    """Return whether ``model_path`` is a direct entry in private app support."""
    try:
        model_dir = Path(getattr(downloader, "model_dir"))
        support_dir = Path(getattr(downloader, "support_dir"))
        # Alternate downloaders must name the immutable app-support root they
        # own.  Merely placing a private ``rag-models`` directory anywhere on
        # disk is not an app-support boundary.
        if model_dir != support_dir / "rag-models":
            return False
        support_metadata = support_dir.lstat()
        if (
            _is_symlink_or_unknown(support_dir)
            or _private_directory_problem(support_metadata) is not None
        ):
            return False
        cache_metadata = model_dir.lstat()
        if (
            _is_symlink_or_unknown(model_dir)
            or _private_directory_problem(cache_metadata) is not None
        ):
            return False
        # Require the lexical cache entry too.  Resolving both parents would
        # accept aliases such as ``rag-models/../rag-models/model.gguf`` (or a
        # symlinked parent) even though the downloader did not hand us the
        # direct cache path it owns.  The ModelDownloader contract returns a
        # direct child, so reject aliases rather than widening the trusted
        # path surface for injected downloaders.
        return model_path.parent == model_dir
    except Exception:
        return False


def _verify_model_path(downloader: object, model_path: Path, manifest: ModelManifest) -> bool:
    # An injected downloader must expose the same app-support cache boundary
    # as ModelDownloader.  A valid digest alone must never authorize a model
    # from an arbitrary project or external path.
    if not _is_private_cache_entry(downloader, model_path) or model_path.name != manifest.model_name:
        return False

    # A downloader abstraction may offer a cache-level verification shortcut,
    # but an embedding provider still needs a regular model file to open.  Do
    # not let that shortcut turn a directory, symlink target, or missing path
    # into a verified model asset.  ``Path.is_file`` follows symlinks, so use
    # lstat to keep alternate downloader implementations from redirecting a
    # local-only model provider outside its verified app-support cache.
    try:
        metadata = model_path.lstat()
        if not _is_private_regular_metadata(metadata) or _is_symlink_or_unknown(model_path):
            return False
    except OSError:
        return False

    cached_model = getattr(downloader, "is_model_cached", None)
    if callable(cached_model):
        try:
            return cached_model(manifest) is True
        except (OSError, TypeError, ValueError):
            return False
    verify_fn = getattr(downloader, "verify_sha256", None)
    if callable(verify_fn):
        try:
            return verify_fn(model_path, manifest.sha256) is True
        except Exception:
            return False
    # Every downloader the worker and preparer accept has verify_sha256, so a
    # downloader without either check is refused rather than hashed here.
    return False
