#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
_PINS_SPEC = importlib.util.spec_from_file_location("exegesis_release_pins", Path(__file__).resolve().with_name("release_pins.py"))
assert _PINS_SPEC and _PINS_SPEC.loader
release_pins = importlib.util.module_from_spec(_PINS_SPEC)
_PINS_SPEC.loader.exec_module(release_pins)
RELEASE_VERSION = release_pins.load()["version"]
APP_ZIP_NAME = f"Exegesis-{RELEASE_VERSION}-macos-arm64-developer-preview.app.zip"
STALE_HOLDER = "Ballard Education" + " LLC"


def _read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def _extract_assigned_version(text: str, variable_name: str) -> str | None:
    pattern = rf'^{re.escape(variable_name)}\s*=\s*"([^"]+)"'
    match = re.search(pattern, text, flags=re.MULTILINE)
    return match.group(1) if match else None


def _check(condition: bool, failures: list[str], message: str) -> None:
    if not condition:
        failures.append(message)


def _check_text_contains(text: str, failures: list[str], needle: str, path: str) -> None:
    _check(needle in text, failures, f"{path} must contain: {needle}")


def _check_text_absent(text: str, failures: list[str], needle: str, path: str) -> None:
    _check(needle not in text, failures, f"{path} still contains stale text: {needle}")


# Each release script that uses a pin, and how it must read it from release_pins.json.
PIN_READERS = (
    ("scripts/release/build_macos_developer_preview.sh", ("version", "bundle_id", "wezterm_tag"), 'scripts/release/release_pins.py {key})"'),
    ("scripts/release/build_packaged_wezterm.sh", ("wezterm_tag", "wezterm_revision"), 'scripts/release/release_pins.py" {key})"'),
    ("scripts/build_sqlite_lembed_metal.sh", ("sqlite_lembed_revision",), 'scripts/release/release_pins.py" {key})}"'),
    ("scripts/release/fetch_wezterm.py", ("wezterm_tag",), '_PINS["{key}"]'),
    ("scripts/release/patch_macos_app_identity.py", ("bundle_id",), '_PINS["{key}"]'),
    ("scripts/release/bundle_native_extensions.py", ("sqlite_lembed_revision",), '_PINS["{key}"]'),
)


def _audit_pins(failures: list[str]) -> None:
    try:
        pins = json.loads(_read("scripts/release/release_pins.json"))
        if not isinstance(pins, dict) or set(pins) != set(release_pins.KEYS):
            raise ValueError("unexpected keys")
    except (OSError, ValueError) as err:
        failures.append(f"scripts/release/release_pins.json must hold exactly {', '.join(release_pins.KEYS)}: {err}")
        return
    pyproject = _read("pyproject.toml")
    _check(_extract_assigned_version(pyproject, "version") == pins["version"], failures, "pyproject.toml version must match the version pin in scripts/release/release_pins.json.")
    for path, keys, reader in PIN_READERS:
        text = _read(path)
        for key in keys:
            _check(reader.replace("{key}", key) in text, failures, f"{path} must read the {key} pin from scripts/release/release_pins.json.")
        for key, value in pins.items():
            _check(not (isinstance(value, str) and value and value in text), failures, f"{path} hardcodes the {key} pin {value}; read it from scripts/release/release_pins.json.")


def _briefcase_app_requires(pyproject: str) -> list[str]:
    """Return the platform-independent Briefcase requires of the app, in declaration order."""
    section = re.search(r"^\[tool\.briefcase\.app\.exegesis_textual\]\s*$(.*?)(?=^\[|\Z)", pyproject, flags=re.MULTILINE | re.DOTALL)
    requires = re.search(r"^requires\s*=\s*\[(.*?)\]", section.group(1), flags=re.MULTILINE | re.DOTALL) if section else None
    return re.findall(r'"([^"]+)"', requires.group(1)) if requires else []


def _audit_versions(failures: list[str]) -> None:
    requirements_txt = _read("client-textual/requirements.txt")
    pyproject = _read("pyproject.toml")
    build_script = _read("scripts/release/build_macos_developer_preview.sh")
    manifest = json.loads(_read("client-textual/src/exegesis_textual/workflow/prompts/writer_system_prompt.manifest.json"))

    _audit_pins(failures)
    _check(
        "--adhoc-sign --no-notarize" in build_script,
        failures,
        "build_macos_developer_preview.sh must use ad-hoc signing without notarization for the Developer preview scope.",
    )
    _check(
        'codesign --verify --deep --strict "$APP_BUNDLE"' in build_script,
        failures,
        "build_macos_developer_preview.sh must verify the packaged app bundle signature with codesign --verify --deep --strict.",
    )
    _check(manifest.get("version") == RELEASE_VERSION, failures, "writer system prompt manifest version must match release version.")

    developer_requires = [line.strip() for line in requirements_txt.splitlines() if line.strip() and not line.strip().startswith("#")]
    briefcase_requires = _briefcase_app_requires(pyproject)
    for req in developer_requires:
        _check(
            req in briefcase_requires,
            failures,
            f"pyproject.toml must declare client-textual/requirements.txt pin: {req}",
        )
    for req in briefcase_requires:
        _check(
            req in developer_requires,
            failures,
            f"client-textual/requirements.txt must declare pyproject.toml Briefcase requirement: {req}",
        )



def _audit_public_docs(failures: list[str]) -> None:
    readme_path = "packaging/public/README.md"
    notes_path = "packaging/public/RELEASE_NOTES.md"
    readme = _read(readme_path)
    notes = _read(notes_path)

    for path, text in ((readme_path, readme), (notes_path, notes)):
        for stale_claim in ("0.1.0.dev1", "0.1.0.dev2", "file-backed", "project-level local confidential mode"):
            _check_text_absent(text.casefold(), failures, stale_claim, path)
        _check_text_contains(text, failures, "Encrypted SQLite", path)
        _check_text_contains(text, failures, "Confidential model use with a loopback OpenAI-compatible endpoint", path)

    _check_text_contains(readme, failures, APP_ZIP_NAME, readme_path)
    _check_text_contains(readme, failures, "local OpenAI-compatible endpoints", readme_path)
    _check_text_contains(readme, failures, "models.exegesis.studio", readme_path)
    _check_text_contains(readme, failures, "App action registry support", readme_path)
    _check_text_contains(readme, failures, "local_openai", readme_path)
    _check_text_contains(readme, failures, "Violet Ballard", readme_path)
    _check_text_absent(readme.casefold(), failures, STALE_HOLDER.casefold(), readme_path)

    _check_text_absent(readme, failures, "Custom OpenAI-compatible endpoints and local confidential projects are planned follow-ups.", readme_path)
    _check_text_absent(readme, failures, "Only Mistral is supported", readme_path)
    _check_text_absent(readme, failures, "Mistral-backed model actions", readme_path)

    _check_text_contains(notes, failures, f"# Exegesis {RELEASE_VERSION} Release Notes", notes_path)
    _check_text_contains(notes, failures, "local OpenAI-compatible endpoints", notes_path)
    _check_text_contains(notes, failures, "App action registry support", notes_path)
    _check_text_absent(notes, failures, "Custom OpenAI-compatible endpoints and local confidential projects are not included yet.", notes_path)


def _audit_public_holder(failures: list[str]) -> None:
    holder_paths = (
        "packaging/public/README.md",
        "packaging/public/CONTRIBUTORS.md",
        "LICENSE.md",
        "pyproject.toml",
        "scripts/release/patch_macos_app_identity.py",
    )
    for path in holder_paths:
        text = _read(path)
        _check_text_contains(text, failures, "Violet Ballard", path)
        _check_text_absent(text.casefold(), failures, STALE_HOLDER.casefold(), path)


def _audit_public_source_manifest(failures: list[str]) -> None:
    manifest_path = ROOT / "packaging" / "release" / "public_source_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    include_paths = set(str(path) for path in manifest.get("include_paths", []))
    deny_fragments = set(str(path) for path in manifest.get("deny_fragments", []))

    for required in (
        "client-textual/src",
        "client-textual/tests",
        "engine/src",
        "shared/src",
        "scripts/release",
        "packaging/public/README.md",
        "packaging/public/RELEASE_NOTES.md",
    ):
        _check(required in include_paths, failures, f"public source manifest must include {required}.")

    for forbidden in (
        ".codex",
        ".agents",
        "packet_garden",
        "infra",
        "milestone",
        "release-reviews",
        "scripts/review",
        "logs",
        "cache",
    ):
        _check(forbidden in deny_fragments, failures, f"public source manifest must deny {forbidden}.")

    result = subprocess.run(
        [sys.executable, "scripts/release/verify_public_source.py", "--manifest-only"],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if result.returncode:
        failures.append("public source manifest validation failed:\n" + result.stdout.strip())


def _public_source_text_paths() -> tuple[str, ...]:
    if str(Path(__file__).resolve().parent) not in sys.path:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    from export_public_source import BINARY_EXPORT_SUFFIXES, _is_denied, included_paths, load_manifest

    manifest = load_manifest(ROOT / "packaging" / "release" / "public_source_manifest.json")
    seen: dict[str, None] = {
        path: None
        for path in (
            "packaging/public/README.md",
            "packaging/public/RELEASE_NOTES.md",
            "packaging/public/CONTRIBUTORS.md",
            "packaging/public/.mailmap",
            "packaging/release/public_source_manifest.json",
            "pyproject.toml",
            "LICENSE.md",
            "client-textual/src/exegesis_textual/workflow/prompts/writer_system_prompt.manifest.json",
            "client-textual/src/exegesis_textual/workflow/prompts/writer_system_prompt.md",
        )
    }
    for rel in included_paths(manifest):
        source = ROOT / rel
        if source.is_dir():
            for path in sorted(source.rglob("*")):
                item_rel = path.relative_to(ROOT)
                if _is_denied(item_rel, manifest) or not path.is_file():
                    continue
                if path.suffix.casefold() in BINARY_EXPORT_SUFFIXES:
                    continue
                seen[item_rel.as_posix()] = None
        elif source.is_file() and source.suffix.casefold() not in BINARY_EXPORT_SUFFIXES:
            seen[rel.as_posix()] = None
    return tuple(seen)


def _audit_secret_markers(failures: list[str]) -> None:
    public_text = "\n".join(_read(path) for path in _public_source_text_paths())
    suspicious_patterns = (
        r"sk-(?!test-)[A-Za-z0-9_-]{20,}",
        r"xai-[A-Za-z0-9_-]{20,}",
        r"AIza[A-Za-z0-9_-]{20,}",
        r"(?<![A-Za-z0-9_])mistral_[A-Za-z0-9_-]{20,}",
        r"gh[pousr]_[A-Za-z0-9_]{20,}",
        r"github_pat_[A-Za-z0-9_]{20,}",
        r"AKIA[0-9A-Z]{16}",
        r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----",
        r"\bPRR-[0-9]+\.[0-9A-Za-z._-]+-[0-9]+\b",
        r"(?<!\\)\.codex/packet_router",
    )
    for pattern in suspicious_patterns:
        _check(re.search(pattern, public_text) is None, failures, f"public release text appears to contain a secret matching {pattern}.")


def _audit_egress_controls(failures: list[str]) -> None:
    wezterm_lua_path = "client-textual/src/exegesis_textual/desktop/resources/wezterm.lua"
    wezterm_lua = _read(wezterm_lua_path)
    _check_text_contains(wezterm_lua, failures, "check_for_updates = false", wezterm_lua_path)
    _check_text_contains(wezterm_lua, failures, "automatically_reload_config = false", wezterm_lua_path)

    fetch_wezterm = _read("scripts/release/fetch_wezterm.py")
    _check(
        'WEZTERM_BASE_URL = f"https://github.com/wezterm/wezterm/releases/download/{WEZTERM_TAG}"' in fetch_wezterm,
        failures,
        "fetch_wezterm.py WEZTERM_BASE_URL must use pinned HTTPS GitHub Releases URL.",
    )
    sqlite_ext = _read("scripts/release/enable_sqlite_extensions.py")
    for var_name in ("PYTHON_URL", "SQLITE_URL"):
        assigned = _extract_assigned_version(sqlite_ext, var_name)
        _check(
            bool(assigned and assigned.startswith("https://")),
            failures,
            f"enable_sqlite_extensions.py {var_name} must use an HTTPS URL.",
        )


def audit_release_readiness() -> None:
    failures: list[str] = []
    _audit_versions(failures)
    _audit_public_docs(failures)
    _audit_public_holder(failures)
    _audit_public_source_manifest(failures)
    _audit_secret_markers(failures)
    _audit_egress_controls(failures)
    if failures:
        raise SystemExit("Release readiness audit failed:\n- " + "\n- ".join(failures))


def main() -> int:
    audit_release_readiness()
    print("release readiness audit passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
