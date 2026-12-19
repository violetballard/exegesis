#!/usr/bin/env python3
"""Fail closed when a push could expose internal Exegesis history or files."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from urllib.parse import urlparse


PUBLIC_REMOTE_NAME = "public"
PUBLIC_REPOSITORY = "github.com/violetballard/exegesis"
PUBLIC_BRANCH = "refs/heads/main"
PUBLIC_SOURCE_BRANCH = "refs/heads/public-publish"
ZERO_SHA = "0" * 40
RELEASE_TAG = re.compile(r"^refs/tags/v[0-9][0-9A-Za-z._-]*$")
# Public-source manifest policy shared by the pre-push hook and the release
# export/verify scripts. This file is copied standalone into .git/hooks, so the
# policy lives here (stdlib only) and the export scripts import it.
HARD_DENY_FRAGMENTS = frozenset(
    {
        ".agents",
        ".codex",
        ".review-home",
        ".review-tmp",
        "cache",
        "infra",
        "integration",
        "logs",
        "milestone",
        "packet_garden",
        "packet_router",
        "pipeline_runbook",
        "release-reviews",
        "remote_monitoring",
        "roadmap",
        "scripts/review",
        "thread_ownership",
        "thread_packet",
    }
)
HARD_DENY_NAMES = frozenset(
    {
        ".ds_store",
        ".env",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
        "build",
        "dist",
        "runtime",
        "vendor",
    }
)
DENIED_NAME_PREFIXES = (".env.",)
DENIED_SUFFIXES = frozenset({".key", ".p12", ".pem", ".pfx", ".pyc", ".pyo"})
ALLOWED_TREE_MODES = {"100644", "100755"}


class GuardError(RuntimeError):
    pass


@dataclass(frozen=True)
class PushUpdate:
    local_ref: str
    local_sha: str
    remote_ref: str
    remote_sha: str


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
    )


def _canonical_repository(url: str) -> str:
    raw = url.strip()
    scp_match = re.fullmatch(r"(?:[^@/]+@)?([^:/]+):(.+)", raw)
    if scp_match and "://" not in raw:
        host, path = scp_match.groups()
    else:
        parsed = urlparse(raw)
        host = parsed.hostname or ""
        path = parsed.path
    normalized_host = host.casefold().rstrip(".")
    if normalized_host == "ssh.github.com":
        normalized_host = "github.com"
    normalized_path = re.sub(r"/+", "/", path).strip("/")
    if normalized_path.casefold().endswith(".git"):
        normalized_path = normalized_path[:-4].rstrip("/")
    return f"{normalized_host}/{normalized_path.casefold()}"


def is_public_remote(remote_name: str, remote_url: str) -> bool:
    return remote_name == PUBLIC_REMOTE_NAME or _canonical_repository(remote_url) == PUBLIC_REPOSITORY


def parse_updates(lines: list[str]) -> list[PushUpdate]:
    updates: list[PushUpdate] = []
    for line in lines:
        fields = line.strip().split()
        if not fields:
            continue
        if len(fields) != 4:
            raise GuardError(f"Malformed pre-push update: {line.rstrip()}")
        updates.append(PushUpdate(*fields))
    return updates


def _manifest_from_commit(repo: Path, commit: str) -> dict[str, object]:
    result = _git(
        repo,
        "show",
        f"{commit}:packaging/release/public_source_manifest.json",
        check=False,
    )
    if result.returncode:
        raise GuardError("Public commit is missing packaging/release/public_source_manifest.json")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise GuardError("Public source manifest is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise GuardError("Public source manifest must be a JSON object")
    return payload


def normalize_manifest_path(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise GuardError(f"Public source manifest {field} entries must be strings")
    raw = value.strip()
    if not raw or raw.startswith("/"):
        raise GuardError(f"Public source manifest {field} contains an invalid path: {value!r}")
    stripped = raw.strip("/")
    if not stripped:
        raise GuardError(f"Public source manifest {field} contains an empty path")
    parsed = PurePosixPath(stripped)
    if not parsed.parts or any(part in {".", ".."} for part in parsed.parts):
        raise GuardError(f"Public source manifest {field} contains path traversal: {value!r}")
    return parsed.as_posix()


def manifest_string_list(manifest: dict[str, object], field: str) -> list[str]:
    raw = manifest.get(field, [])
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item.strip() for item in raw):
        raise GuardError(f"Public source manifest {field} must be a list of non-empty strings")
    return [item.strip() for item in raw]


def manifest_include_paths(manifest: dict[str, object]) -> list[str]:
    raw = manifest.get("include_paths", [])
    if not isinstance(raw, list) or not raw:
        raise GuardError("Public source manifest include_paths must be a non-empty list")
    return [normalize_manifest_path(item, "include_paths") for item in raw]


def manifest_deny_rules(manifest: dict[str, object]) -> tuple[frozenset[str], frozenset[str]]:
    """Return the casefolded (deny_fragments, deny_names) for a manifest."""
    deny_fragments = HARD_DENY_FRAGMENTS | {
        fragment.casefold() for fragment in manifest_string_list(manifest, "deny_fragments")
    }
    deny_names = HARD_DENY_NAMES | {
        name.casefold() for name in manifest_string_list(manifest, "exclude_names")
    }
    return deny_fragments, deny_names


def is_denied_path(path: str, deny_fragments: frozenset[str], deny_names: frozenset[str]) -> bool:
    parsed = PurePosixPath(path)
    for part in parsed.parts:
        folded = part.casefold()
        if folded in deny_names or folded.startswith(DENIED_NAME_PREFIXES):
            return True
    lowered = parsed.as_posix().casefold()
    if any(fragment in lowered for fragment in deny_fragments):
        return True
    return parsed.suffix.casefold() in DENIED_SUFFIXES


def manifest_denies(path: str, manifest: dict[str, object]) -> bool:
    return is_denied_path(path, *manifest_deny_rules(manifest))


def manifest_root_file_mappings(manifest: dict[str, object]) -> dict[str, str]:
    raw_mappings = manifest.get("root_file_mappings", {})
    if not isinstance(raw_mappings, dict):
        raise GuardError("Public source manifest root_file_mappings must be a JSON object")
    include_set = set(manifest_include_paths(manifest))
    deny_fragments, deny_names = manifest_deny_rules(manifest)
    mappings: dict[str, str] = {}
    for raw_source, raw_destination in raw_mappings.items():
        source = normalize_manifest_path(raw_source, "root_file_mappings")
        destination = normalize_manifest_path(raw_destination, "root_file_mappings")
        if source not in include_set:
            raise GuardError(
                f"Public source manifest root_file_mappings source must be in include_paths: {source}"
            )
        if is_denied_path(source, deny_fragments, deny_names) or is_denied_path(
            destination, deny_fragments, deny_names
        ):
            raise GuardError(
                f"Public source manifest root_file_mappings includes a denied path: {source} -> {destination}"
            )
        mappings[source] = destination
    return mappings


def allowed_destinations(manifest: dict[str, object]) -> tuple[str, ...]:
    mappings = manifest_root_file_mappings(manifest)
    deny_fragments, deny_names = manifest_deny_rules(manifest)
    destinations: set[str] = set()
    for source in manifest_include_paths(manifest):
        if is_denied_path(source, deny_fragments, deny_names):
            raise GuardError(f"Public source manifest includes a denied path: {source}")
        destinations.add(mappings.get(source, source))
    return tuple(sorted(destinations))


def path_is_allowed(path: str, destinations: tuple[str, ...]) -> bool:
    return any(path == destination or path.startswith(destination + "/") for destination in destinations)


def _tree_entry_offence(
    entry: str,
    destinations: tuple[str, ...],
    deny_fragments: frozenset[str],
    deny_names: frozenset[str],
) -> tuple[str, bool]:
    """Parse one ``git ls-tree -r -z`` entry; return its path and whether it may not be published."""
    if "\t" not in entry:
        raise GuardError(f"Malformed git ls-tree entry: {entry!r}")
    metadata, raw_path = entry.split("\t", 1)
    meta_parts = metadata.split()
    if len(meta_parts) != 3:
        raise GuardError(f"Malformed git ls-tree metadata: {metadata!r}")
    mode, obj_type, _sha = meta_parts
    parsed_path = PurePosixPath(raw_path)
    path = parsed_path.as_posix()
    offending = (
        mode not in ALLOWED_TREE_MODES
        or obj_type != "blob"
        or raw_path.startswith("/")
        or any(part in {".", ".."} for part in parsed_path.parts)
        or is_denied_path(path, deny_fragments, deny_names)
        or not path_is_allowed(path, destinations)
    )
    return path, offending


def validate_public_tree(repo: Path, commit: str) -> None:
    manifest = _manifest_from_commit(repo, commit)
    destinations = allowed_destinations(manifest)
    deny_fragments, deny_names = manifest_deny_rules(manifest)
    entries = [
        entry
        for entry in _git(repo, "ls-tree", "-r", "-z", commit).stdout.split("\0")
        if entry
    ]
    offenders = [
        path
        for path, offending in (
            _tree_entry_offence(entry, destinations, deny_fragments, deny_names) for entry in entries
        )
        if offending
    ]
    if offenders:
        sample = "\n".join(f"  - {path}" for path in offenders[:20])
        raise GuardError(f"Public push contains denied or unmanifested files:\n{sample}")


def validate_public_history(repo: Path, old_commit: str, new_commit: str) -> None:
    introduced = _git(repo, "rev-list", "--reverse", f"{old_commit}..{new_commit}").stdout.splitlines()
    if not introduced:
        validate_public_tree(repo, new_commit)
        return
    for commit in introduced:
        parents = _git(repo, "rev-list", "--parents", "-n", "1", commit).stdout.split()
        if len(parents) > 2:
            raise GuardError(f"Public history must remain linear; merge commit rejected: {commit}")
        validate_public_tree(repo, commit)


def _require_commit(repo: Path, sha: str) -> str:
    result = _git(repo, "rev-parse", f"{sha}^{{commit}}", check=False)
    if result.returncode:
        raise GuardError(f"Public ref does not resolve to a commit: {sha}")
    return result.stdout.strip()


def _require_ancestor(repo: Path, ancestor: str, descendant: str, message: str) -> None:
    result = _git(repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    if result.returncode:
        raise GuardError(message)


def _validate_ref_targets(updates: list[PushUpdate]) -> None:
    seen_remote_refs: set[str] = set()
    for update in updates:
        if update.remote_ref in seen_remote_refs:
            raise GuardError(f"Duplicate pre-push update for remote ref: {update.remote_ref}")
        seen_remote_refs.add(update.remote_ref)
        if update.local_sha == ZERO_SHA:
            raise GuardError("Public ref deletion requires an isolated, explicitly audited repository")
        if update.remote_ref != PUBLIC_BRANCH and not RELEASE_TAG.fullmatch(update.remote_ref):
            raise GuardError(
                f"Public remote accepts only {PUBLIC_BRANCH} and version tags; rejected {update.remote_ref}"
            )


def _validate_main_fast_forward(repo: Path, main_update: PushUpdate) -> str:
    if main_update.local_ref != PUBLIC_SOURCE_BRANCH:
        raise GuardError(
            f"Public main must be pushed from {PUBLIC_SOURCE_BRANCH}; rejected {main_update.local_ref}"
        )
    main_commit = _require_commit(repo, main_update.local_sha)
    if main_update.remote_sha == ZERO_SHA:
        raise GuardError("Initial public-main creation requires an isolated, explicitly audited repository")
    _require_ancestor(
        repo,
        main_update.remote_sha,
        main_commit,
        "Public main push is not a fast-forward from the fetched public history",
    )
    validate_public_history(repo, main_update.remote_sha, main_commit)
    return main_commit


def _fetched_public_main(repo: Path) -> str:
    remote_main = _git(repo, "rev-parse", "refs/remotes/public/main", check=False)
    if remote_main.returncode:
        raise GuardError("Fetch public/main before publishing a release tag")
    return remote_main.stdout.strip()


def _validate_release_tags(repo: Path, updates: list[PushUpdate], main_commit: str) -> None:
    for update in updates:
        if not RELEASE_TAG.fullmatch(update.remote_ref):
            continue
        if update.local_ref != update.remote_ref:
            raise GuardError(f"Release tag must keep its exact name: {update.remote_ref}")
        if update.remote_sha != ZERO_SHA:
            raise GuardError(f"Existing public release tags cannot be overwritten: {update.remote_ref}")
        tag_commit = _require_commit(repo, update.local_sha)
        _require_ancestor(
            repo,
            tag_commit,
            main_commit,
            f"Release tag is not reachable from public main: {update.remote_ref}",
        )
        validate_public_tree(repo, tag_commit)


def validate_updates(repo: Path, updates: list[PushUpdate]) -> None:
    if not updates:
        return
    _validate_ref_targets(updates)
    main_update = next((update for update in updates if update.remote_ref == PUBLIC_BRANCH), None)
    if main_update:
        main_commit = _validate_main_fast_forward(repo, main_update)
    else:
        main_commit = _fetched_public_main(repo)
    _validate_release_tags(repo, updates, main_commit)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print("usage: public_push_guard.py <remote-name> <remote-url>", file=sys.stderr)
        return 2
    remote_name, remote_url = args
    if not is_public_remote(remote_name, remote_url):
        return 0
    repo_result = _git(Path.cwd(), "rev-parse", "--show-toplevel", check=False)
    if repo_result.returncode:
        print("PUBLIC PUSH BLOCKED: not inside a Git worktree", file=sys.stderr)
        return 1
    repo = Path(repo_result.stdout.strip())
    try:
        validate_updates(repo, parse_updates(sys.stdin.readlines()))
    except GuardError as exc:
        print(f"PUBLIC PUSH BLOCKED: {exc}", file=sys.stderr)
        print(
            "Use the sanitized public-publish branch and an explicit audited release push.",
            file=sys.stderr,
        )
        return 1
    print("public push guard: sanitized refs and history verified", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
