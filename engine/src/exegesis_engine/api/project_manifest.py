from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from exegesis_engine.audit.image_store import publish_atomically


PROJECT_MANIFEST_PATH = Path(".exegesis") / "project.json"


def project_manifest_text(project_root: Path, name: str, confidentiality: str) -> str:
    return json.dumps(
        {"name": name, "slug": project_root.name, "confidentiality": confidentiality},
        indent=2,
        sort_keys=True,
    ) + "\n"


def _publish_renamed_project_manifest(project_root: Path, name: str) -> Callable[[], None]:
    manifest = project_root / PROJECT_MANIFEST_PATH
    if manifest.is_symlink() or manifest.parent.is_symlink():
        raise ValueError("Project rename does not follow symbolic links.")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    try:
        original = manifest.read_bytes()
    except FileNotFoundError:
        original = None
    try:
        previous = json.loads(original.decode("utf-8")) if original is not None else {}
    except json.JSONDecodeError:
        previous = {}
    if not isinstance(previous, dict):
        raise ValueError("The project manifest must be a JSON object.")
    confidentiality = "confidential" if previous.get("confidentiality") == "confidential" else "non_confidential"
    contents = project_manifest_text(project_root, name, confidentiality).encode("utf-8")
    identity = publish_atomically(manifest, contents)

    def restore_manifest() -> None:
        try:
            info = manifest.lstat()
        except FileNotFoundError:
            return
        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != identity:
            return
        if original is None:
            manifest.unlink()
        else:
            publish_atomically(manifest, original)

    return restore_manifest
