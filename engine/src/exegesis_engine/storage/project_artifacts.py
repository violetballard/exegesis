"""Project-scoped artifacts stored only inside the encrypted SQLite database."""
from __future__ import annotations

import base64
import re
from copy import deepcopy
from pathlib import Path, PurePosixPath
from typing import Any

from exegesis_engine.storage.sqlite_store import TrustStoreDB, resolve_project_credentials


class ProjectArtifactStore:
    def __init__(self, root: Path | str, *, namespace: str, db: TrustStoreDB | None = None) -> None:
        if type(namespace) is not str or not re.fullmatch(r"[A-Za-z0-9_.-]+", namespace) or namespace in {".", ".."}:
            raise ValueError("artifact namespace must be a single non-empty component")
        self.root = Path(root)
        legacy = self.root / namespace
        if legacy.exists() or legacy.is_symlink():
            raise ValueError("File-backed artifact storage is unsupported; existing artifacts were preserved")
        if db is not None and not isinstance(db, TrustStoreDB):
            raise TypeError("artifact database must be a canonical TrustStoreDB")
        if db is not None and db.project_root.resolve() != self.root.resolve():
            raise ValueError("artifact database belongs to a different project")
        if db is None:
            password, recovery_key = resolve_project_credentials(self.root)
            db = TrustStoreDB(self.root, password=password, recovery_key=recovery_key)
        self.db = db
        self.namespace = namespace

    def _key(self, name: str) -> str:
        if type(name) is not str or not name or "\\" in name or "\x00" in name:
            raise ValueError("artifact name must be a non-empty relative identifier")
        path = PurePosixPath(name)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in name.split("/")):
            raise ValueError("artifact name must remain inside its namespace")
        return f"artifact_v1:{self.namespace}:{name}"

    def read_json(self, name: str, *, default: Any) -> Any:
        record = self.db.get_project_metadata(self._key(name))
        if record is None:
            return deepcopy(default)
        if type(record) is not dict or record.get("kind") != "json" or "value" not in record:
            raise ValueError("Stored JSON artifact has an invalid envelope")
        return record["value"]

    def write_json(self, name: str, payload: Any) -> None:
        self.db.set_project_metadata(self._key(name), {"kind": "json", "value": payload})

    def read_blob(self, name: str) -> bytes:
        record = self.db.get_project_metadata(self._key(name))
        if record is None:
            raise FileNotFoundError("Project artifact is not stored")
        if type(record) is not dict or record.get("kind") != "blob" or type(record.get("value")) is not str:
            raise ValueError("Stored binary artifact has an invalid envelope")
        return base64.b64decode(record["value"], validate=True)

    def write_blob(self, name: str, payload: bytes) -> None:
        if type(payload) is not bytes:
            raise TypeError("Binary artifact content must be bytes")
        self.db.set_project_metadata(self._key(name), {"kind": "blob", "value": base64.b64encode(payload).decode("ascii")})

    def has_blob(self, name: str) -> bool:
        record = self.db.get_project_metadata(self._key(name))
        return type(record) is dict and record.get("kind") == "blob"

    def discard(self, name: str) -> None:
        self.db.set_project_metadata(self._key(name), None)
