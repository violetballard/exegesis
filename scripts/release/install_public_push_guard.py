#!/usr/bin/env python3
"""Install the repository-local guard that makes the public remote fetch-only."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from public_push_guard import is_public_remote


ROOT = Path(__file__).resolve().parents[2]
GUARD_SOURCE = ROOT / "scripts" / "release" / "public_push_guard.py"
FETCH_REFSPEC = "+refs/heads/main:refs/remotes/public/main"
DISABLED_PUSH_URL = "public-push-disabled://use-an-explicit-audited-release-push"
HOOK_MARKER = "# Exegesis public push boundary"


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
    )


def _hook_paths() -> tuple[Path, Path]:
    common = _git("rev-parse", "--git-common-dir").stdout.strip()
    common_dir = (ROOT / common).resolve() if not Path(common).is_absolute() else Path(common)
    return common_dir / "hooks" / "pre-push", common_dir / "hooks" / "exegesis-public-push-guard.py"


def _public_remote_names() -> set[str]:
    names = {"public"}
    result = _git("config", "--local", "--get-regexp", r"^remote\..*\.(url|pushurl)$", check=False)
    for line in result.stdout.splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) != 2:
            continue
        key, value = parts
        remote_name = key.removeprefix("remote.").rsplit(".", 1)[0]
        if is_public_remote(remote_name, value):
            names.add(remote_name)
    return names


def _targets_public_remote(remote_or_url: str, public_remotes: set[str]) -> bool:
    return remote_or_url in public_remotes or is_public_remote(remote_or_url, remote_or_url)


def _local_config_values(key: str) -> list[str]:
    return [
        line.strip()
        for line in _git("config", "--local", "--get-all", key, check=False).stdout.splitlines()
        if line.strip()
    ]


def _public_tracking_entries(public_remotes: set[str]) -> list[str]:
    """Return local branch.*.remote/pushRemote keys that point at the public remote.

    The managed ``branch.public-publish.remote = public`` entry is excluded.
    """
    result = _git("config", "--local", "--get-regexp", r"^branch\..*\.(remote|pushRemote)$", check=False)
    keys: list[str] = []
    for line in result.stdout.splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) != 2:
            continue
        key, value = parts
        if not _targets_public_remote(value, public_remotes):
            continue
        if key == "branch.public-publish.remote" and value == "public":
            continue
        keys.append(key)
    return keys


def _pushes_by_default_to_public(public_remotes: set[str]) -> bool:
    return any(_targets_public_remote(value, public_remotes) for value in _local_config_values("remote.pushDefault"))


def _untrack_public_remote(key: str) -> None:
    if key.endswith(".pushRemote"):
        _git("config", "--local", "--unset-all", key, check=False)
        return
    section = key.removesuffix(".remote")
    _git("config", "--local", "--unset-all", key, check=False)
    _git("config", "--local", "--unset-all", section + ".merge", check=False)
    _git("config", "--local", "--unset-all", section + ".pushRemote", check=False)


def _remove_dangerous_public_tracking() -> None:
    _git("config", "--local", "--unset-all", "core.hooksPath", check=False)
    public_remotes = _public_remote_names()
    for remote_name in sorted(public_remotes - {"public"}):
        _git("config", "--local", "--replace-all", f"remote.{remote_name}.pushurl", DISABLED_PUSH_URL)
    for key in _public_tracking_entries(public_remotes):
        _untrack_public_remote(key)
    if _pushes_by_default_to_public(public_remotes):
        _git("config", "--local", "--unset-all", "remote.pushDefault", check=False)


def install() -> None:
    hook, installed_guard = _hook_paths()
    hook.parent.mkdir(parents=True, exist_ok=True)
    if hook.exists() and HOOK_MARKER not in hook.read_text(encoding="utf-8", errors="replace"):
        raise SystemExit(f"Refusing to replace an unrelated pre-push hook: {hook}")
    shutil.copy2(GUARD_SOURCE, installed_guard)
    installed_guard.chmod(0o755)
    hook.write_text(
        "#!/bin/sh\n"
        f"{HOOK_MARKER}\n"
        'common_dir=$(git rev-parse --git-common-dir) || exit 1\n'
        'exec python3 "$common_dir/hooks/exegesis-public-push-guard.py" "$@"\n',
        encoding="utf-8",
    )
    hook.chmod(0o755)

    _git("config", "--local", "--replace-all", "remote.public.fetch", FETCH_REFSPEC)
    _git("config", "--local", "--replace-all", "remote.public.pushurl", DISABLED_PUSH_URL)
    _git("config", "--local", "--replace-all", "push.default", "nothing")
    _git("config", "--local", "--replace-all", "branch.public-publish.remote", "public")
    _git("config", "--local", "--replace-all", "branch.public-publish.merge", "refs/heads/main")
    _remove_dangerous_public_tracking()

    refs = _git("for-each-ref", "--format=%(refname)", "refs/remotes/public/").stdout.splitlines()
    for ref in refs:
        if ref != "refs/remotes/public/main":
            _git("update-ref", "--no-deref", "-d", ref)


def _check_hook_files(hook: Path, installed_guard: Path) -> list[str]:
    failures: list[str] = []
    if (
        not hook.exists()
        or not os.access(hook, os.X_OK)
        or HOOK_MARKER not in hook.read_text(encoding="utf-8", errors="replace")
    ):
        failures.append("managed pre-push hook is missing")
    if (
        not installed_guard.exists()
        or not os.access(installed_guard, os.X_OK)
        or installed_guard.read_bytes() != GUARD_SOURCE.read_bytes()
    ):
        failures.append("installed public push guard is missing or stale")
    return failures


def _check_remote_config(public_remotes: set[str]) -> list[str]:
    failures: list[str] = []
    expected = {
        "remote.public.fetch": FETCH_REFSPEC,
        "remote.public.pushurl": DISABLED_PUSH_URL,
        "push.default": "nothing",
        "branch.public-publish.remote": "public",
        "branch.public-publish.merge": "refs/heads/main",
    }
    for remote_name in sorted(public_remotes - {"public"}):
        expected[f"remote.{remote_name}.pushurl"] = DISABLED_PUSH_URL
    for key, value in expected.items():
        values = _local_config_values(key)
        if values != [value]:
            actual: object = values[0] if len(values) == 1 else (values if values else "")
            failures.append(f"{key} must be {value!r}, got {actual!r}")
    return failures


def _check_hooks_path(hook: Path) -> list[str]:
    failures: list[str] = []
    hooks_paths = [
        line.strip()
        for line in _git("config", "--get-all", "core.hooksPath", check=False).stdout.splitlines()
        if line.strip()
    ]
    for raw_hooks_path in hooks_paths:
        resolved_hooks = (ROOT / raw_hooks_path).resolve() if not Path(raw_hooks_path).is_absolute() else Path(raw_hooks_path).resolve()
        if resolved_hooks != hook.parent.resolve():
            failures.append(f"core.hooksPath overrides managed hook directory: {raw_hooks_path}")
    return failures


def _check_tracking_branches(public_remotes: set[str]) -> list[str]:
    failures = [f"feature branch tracks public remote: {key}" for key in _public_tracking_entries(public_remotes)]
    if _pushes_by_default_to_public(public_remotes):
        failures.append("remote.pushDefault targets public remote")
    return failures


def _check_public_remote_refs() -> list[str]:
    failures: list[str] = []
    public_main = _git("rev-parse", "--verify", "refs/remotes/public/main", check=False)
    if public_main.returncode:
        failures.append("refs/remotes/public/main is missing; fetch the public remote")
    remote_refs = _git("for-each-ref", "--format=%(refname)", "refs/remotes/public/").stdout.splitlines()
    unexpected_refs = [ref for ref in remote_refs if ref != "refs/remotes/public/main"]
    if unexpected_refs:
        failures.append("unexpected public remote-tracking refs: " + ", ".join(unexpected_refs))
    return failures


def check_installation() -> None:
    hook, installed_guard = _hook_paths()
    public_remotes = _public_remote_names()
    failures = [
        *_check_hook_files(hook, installed_guard),
        *_check_remote_config(public_remotes),
        *_check_hooks_path(hook),
        *_check_tracking_branches(public_remotes),
        *_check_public_remote_refs(),
    ]
    if failures:
        raise SystemExit("Public push guard is not installed safely:\n- " + "\n- ".join(failures))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        check_installation()
        print("public push guard installation verified")
    else:
        install()
        check_installation()
        print("public remote is fetch-only; guarded explicit publication is installed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
