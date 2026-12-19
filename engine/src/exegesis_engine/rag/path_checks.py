"""Fail-closed file-type checks shared by the downloader, embeddings and model checks.

Both helpers read the real ``os`` and ``stat`` modules of this module, so a
test that swaps another module's ``os`` for a proxy does not change what they
report.  Each answers the cautious way when the file type cannot be
established: an unknown entry is never a regular file, and it may be a link.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path


def _is_reg_mode(st_mode: object) -> bool:
    """Return whether ``st_mode`` is an integer mode naming a regular file."""
    if isinstance(st_mode, int) and not isinstance(st_mode, bool):
        try:
            return stat.S_ISREG(st_mode)
        except Exception:
            return False
    return False


def _is_symlink_or_unknown(path: Path | str) -> bool:
    """Return whether ``path`` is a symlink, or an entry whose type cannot be established.

    A missing path (or a missing parent) is not a link and returns False.
    Any other ``lstat`` failure, and a mode that is not an integer, returns
    True, so callers that refuse links also refuse what they cannot classify.
    """
    try:
        st = os.lstat(path)
        mode = getattr(st, "st_mode", None)
        if not isinstance(mode, int) or isinstance(mode, bool):
            return True
        return bool(stat.S_ISLNK(mode))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except Exception:
        return True
