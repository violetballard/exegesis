"""Descriptor-checked regular-file reads and the root-alias policy for storage.

Storage reads persisted artifacts in several places: corrupt-artifact recovery,
vault metadata, the installation identity and its key, read-only diagnostics,
and explicit document import. Each must refuse a symlink at the final name
(unless the caller deliberately follows one), must never block on a FIFO or
other special node, and must classify the very descriptor whose bytes it
returns, so a node swapped in after an earlier ``lstat`` cannot be read.

Two permission policies exist, and the caller chooses one by passing
``harden_private_permissions``:

* read-only (the default): the file is never modified. Recovery, vault
  metadata, diagnostics and import use this; diagnostics in particular must not
  mutate disk.
* permission-hardening: a file that grants any group or other permission is
  restricted to ``0600`` through its open descriptor, and the read fails when
  the restriction does not take. The installation identity and its key use
  this.

A caller that must bound memory passes ``max_bytes``: the descriptor's size
is checked before reading, at most one byte past the limit is read, and a file
over the limit (including one that grows after the size check) is refused.
Explicit import uses this.

Failures are reported as :class:`NotRegularFileError`,
:class:`InsecureFilePermissionsError` and :class:`FileTooLargeError` (all
``OSError``), and an ``OSError`` from opening the path propagates unchanged, so
each caller keeps translating them into its own error type and message.

Root-alias policy. Symlink-alias walks skip a component only when it is a
platform alias that every path on the system passes through. Two policies are
in use and they deliberately differ:

* :func:`is_platform_root_alias` exempts only the named macOS aliases
  ``/var -> /private/var`` and ``/tmp -> /private/tmp``, confirmed by resolving
  the component. The trust store (``sqlite_store._verify_not_symlink``) and the
  project store's path checks use it.
* ``_corrupt_artifacts.state_root_uses_symlink_alias`` exempts any symlink
  directly beneath the filesystem anchor. The vault, session, basket and
  context-set state roots use it.

Do not merge the two without characterizing every caller: narrowing the second
would reject state roots that open today, and widening the first would let a
swapped top-level link redirect the trust store.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

_PLATFORM_ROOT_ALIASES = frozenset(
    {
        ("/var", "/private/var"),
        ("/tmp", "/private/tmp"),
    }
)


class NotRegularFileError(OSError):
    """The opened descriptor is not a regular file (FIFO, device, directory...)."""


class FileTooLargeError(OSError):
    """The file holds more bytes than the caller's ``max_bytes`` limit."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__(f"file is larger than {max_bytes} bytes")
        self.max_bytes = max_bytes


class InsecureFilePermissionsError(OSError):
    """A private file still grants group or other access after hardening."""

    def __init__(self, mode: int) -> None:
        super().__init__(f"file mode {oct(mode)} grants group or other access")
        self.mode = mode


def open_nonblocking_descriptor(path: Path | str, *, follow_symlink: bool = False) -> int:
    """Open *path* read-only without waiting for a FIFO writer.

    The final component is not followed unless *follow_symlink* is true. Any
    ``OSError`` from ``os.open`` propagates unchanged so callers can inspect its
    ``errno``. The caller owns the returned descriptor.
    """

    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if not follow_symlink:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    return os.open(path, flags)


def read_regular_descriptor(
    descriptor: int,
    *,
    harden_private_permissions: bool = False,
    max_bytes: int | None = None,
) -> bytes:
    """Classify an open descriptor, apply the permission policy, then read it.

    With *max_bytes*, a file whose size exceeds it is refused before reading,
    and at most ``max_bytes + 1`` bytes are read so a file that grows after
    the size check is still refused. The descriptor is left open for the
    caller to close.
    """

    file_stat = os.fstat(descriptor)
    if not stat.S_ISREG(file_stat.st_mode):
        raise NotRegularFileError("not a regular file")
    if harden_private_permissions and (file_stat.st_mode & 0o077) != 0:
        try:
            os.fchmod(descriptor, 0o600)
        except OSError:
            pass
        file_stat = os.fstat(descriptor)
        if (file_stat.st_mode & 0o077) != 0:
            raise InsecureFilePermissionsError(file_stat.st_mode)
    if max_bytes is None:
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            return stream.read()
    if file_stat.st_size > max_bytes:
        raise FileTooLargeError(max_bytes)
    with os.fdopen(descriptor, "rb", closefd=False) as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise FileTooLargeError(max_bytes)
    return raw


def read_regular_file_bytes(
    path: Path | str,
    *,
    follow_symlink: bool = False,
    harden_private_permissions: bool = False,
) -> bytes:
    """Open, classify and read one regular file through a single descriptor."""

    descriptor = open_nonblocking_descriptor(path, follow_symlink=follow_symlink)
    try:
        return read_regular_descriptor(
            descriptor, harden_private_permissions=harden_private_permissions
        )
    finally:
        os.close(descriptor)


def is_platform_root_alias(path: Path) -> bool:
    """Return ``True`` when *path* is a named platform root alias.

    Only a component directly beneath the anchor qualifies, and only when it
    resolves to its named target (macOS ``/var`` and ``/tmp``). See the module
    docstring for how this differs from the state-root alias guard.
    """

    try:
        if path.parent != path.parent.parent:
            return False
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    return (str(path), str(resolved)) in _PLATFORM_ROOT_ALIASES
