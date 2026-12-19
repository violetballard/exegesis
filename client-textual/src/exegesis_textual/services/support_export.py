"""Private, project-local destinations for already-redacted support exports."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re


def write_project_support_bundle(project_root: Path, bundle_id: str, payload: dict) -> Path:
    if re.fullmatch(r"support-[0-9a-f]{32}", bundle_id) is None:
        raise ValueError("Invalid support bundle identifier")
    serialized = json.dumps(payload, indent=2) + "\n"
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(project_root, directory_flags)
    try:
        try:
            os.mkdir(".support", mode=0o700, dir_fd=root_fd)
        except FileExistsError:
            pass
        support_fd = os.open(".support", directory_flags, dir_fd=root_fd)
        try:
            os.fchmod(support_fd, 0o700)
            name = f"{bundle_id}.json"
            file_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=support_fd)
            try:
                with os.fdopen(file_fd, "w", encoding="utf-8") as stream:
                    stream.write(serialized)
                    stream.flush()
                    os.fsync(stream.fileno())
            except BaseException:
                os.unlink(name, dir_fd=support_fd)
                raise
        finally:
            os.close(support_fd)
    finally:
        os.close(root_fd)
    return Path(project_root) / ".support" / name
