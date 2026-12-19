#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import plistlib
import shutil
import sys

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from release_helpers import repair_wezterm_permissions

ROOT = Path(__file__).resolve().parents[2]
_PINS = json.loads(Path(__file__).resolve().with_name("release_pins.json").read_text(encoding="utf-8"))
APP_NAME = "Exegesis"
BUNDLE_ID = _PINS["bundle_id"]
ICON_SOURCE = ROOT / "packaging" / "macos" / "AppIcon.icns"
WEZTERM_VENDOR_APP = ROOT / "packaging" / "macos" / "vendor" / "WezTerm.app"
VISIBLE_PLIST_KEYS = (
    "CFBundleName",
    "CFBundleDisplayName",
    "CFBundleGetInfoString",
    "NSHumanReadableCopyright",
)
FORBIDDEN_PLIST_KEYS = (
    "NSAppleScriptEnabled",
    "OSAScriptingDefinition",
    "NSServices",
    "CFBundleURLTypes",
    "NSAppleEventsUsageDescription",
)
NESTED_STRIP_PLIST_KEYS = (
    "CFBundleDocumentTypes",
    "NSCalendarsUsageDescription",
    "NSCameraUsageDescription",
    "NSContactsUsageDescription",
    "NSLocationAlwaysUsageDescription",
    "NSLocationUsageDescription",
    "NSLocationWhenInUseUsageDescription",
    "NSMicrophoneUsageDescription",
    "NSRemindersUsageDescription",
    "NSSystemAdministrationUsageDescription",
)
NESTED_FILE_ACCESS_DESCRIPTIONS = {
    "NSDocumentsFolderUsageDescription": (
        "Exegesis accesses your Documents folder to open and save local projects and import or export files you select."
    ),
    "NSDownloadsFolderUsageDescription": (
        "Exegesis accesses your Downloads folder when you import or export files you select there."
    ),
}


def read_plist(path: Path) -> dict[str, object]:
    with path.open("rb") as handle:
        return plistlib.load(handle)


def write_plist(path: Path, payload: dict[str, object]) -> None:
    with path.open("wb") as handle:
        plistlib.dump(payload, handle, sort_keys=False)


def patch_info_plist(
    plist_path: Path,
    *,
    app_name: str = APP_NAME,
    bundle_id: str | None = None,
    icon_file: str = "AppIcon",
) -> None:
    if plist_path.is_symlink():
        raise SystemExit(f"Refusing to patch symlinked Info.plist: {plist_path}")
    payload = read_plist(plist_path)
    payload["CFBundleName"] = app_name
    payload["CFBundleDisplayName"] = app_name
    payload["CFBundleIconFile"] = icon_file
    if bundle_id:
        payload["CFBundleIdentifier"] = bundle_id
    if "CFBundleGetInfoString" in payload:
        payload["CFBundleGetInfoString"] = app_name
    if "NSHumanReadableCopyright" in payload:
        payload["NSHumanReadableCopyright"] = "Copyright Violet Ballard"
    for key in FORBIDDEN_PLIST_KEYS:
        payload.pop(key, None)
    write_plist(plist_path, payload)


def copy_wezterm_runtime(app_bundle: Path, wezterm_app: Path = WEZTERM_VENDOR_APP) -> Path:
    if not wezterm_app.is_dir() or wezterm_app.is_symlink():
        raise SystemExit(f"Pinned WezTerm runtime is missing: {wezterm_app}")
    resources = app_bundle / "Contents" / "Resources"
    resources.mkdir(parents=True, exist_ok=True)
    destination = resources / "WezTerm.app"
    if destination.is_symlink():
        raise SystemExit(f"Refusing to replace symlinked WezTerm runtime: {destination}")
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(wezterm_app, destination, symlinks=True)
    repair_wezterm_permissions(destination)
    return destination


def install_packaged_gui(app_bundle: Path, gui: Path) -> None:
    if gui.is_symlink():
        raise SystemExit(f"Refusing to install symlinked packaged terminal executable: {gui}")
    resolved_gui = gui.resolve()
    if not resolved_gui.is_file() or len(resolved_gui.parents) < 3:
        raise SystemExit("Expected the packaged terminal executable and its upstream license.")
    source = resolved_gui.parents[2]
    licenses = {
        "WezTerm.txt": source / "LICENSE.md",
        "WezTerm-bundled-fonts-OFL.txt": source / "assets/fonts/LICENSE_OFL.txt",
        "WezTerm-Powerline.txt": source / "assets/fonts/LICENSE_POWERLINE_EXTRA.txt",
    }
    if not all(path.is_file() and not path.is_symlink() for path in licenses.values()):
        raise SystemExit("Missing upstream terminal or bundled font license notices.")
    resources = app_bundle / "Contents" / "Resources"
    if resources.is_symlink():
        raise SystemExit(f"Refusing to install packaged terminal into symlinked Resources directory: {resources}")
    destination = resources / "WezTerm.app" / "Contents" / "MacOS" / "wezterm-gui"
    if destination.is_symlink() or not destination.is_file():
        raise SystemExit("Copy the pinned terminal bundle before installing its packaged GUI.")
    shutil.copy2(resolved_gui, destination)
    repair_wezterm_permissions(destination.parents[2])
    notices = resources / "native-licenses"
    if notices.is_symlink():
        raise SystemExit(f"Refusing to write native licenses into symlinked directory: {notices}")
    notices.mkdir(parents=True, exist_ok=True)
    for name, license_file in licenses.items():
        target_notice = notices / name
        if target_notice.is_symlink():
            raise SystemExit(f"Refusing to overwrite symlinked native license notice: {target_notice}")
        shutil.copy2(license_file, target_notice)


def copy_icon_resources(app_bundle: Path, icon_source: Path = ICON_SOURCE) -> None:
    if not icon_source.is_file() or icon_source.is_symlink():
        raise SystemExit(f"Generated app icon is missing: {icon_source}")
    resources = app_bundle / "Contents" / "Resources"
    resources.mkdir(parents=True, exist_ok=True)
    top_icon = resources / "AppIcon.icns"
    if top_icon.is_symlink():
        raise SystemExit(f"Refusing to overwrite symlinked app icon: {top_icon}")
    shutil.copy2(icon_source, top_icon)
    nested_resources = app_bundle / "Contents" / "Resources" / "WezTerm.app" / "Contents" / "Resources"
    if nested_resources.is_dir():
        nested_icon = nested_resources / "AppIcon.icns"
        if nested_icon.is_symlink():
            raise SystemExit(f"Refusing to overwrite symlinked app icon: {nested_icon}")
        shutil.copy2(icon_source, nested_icon)


def patch_app_bundle(app_bundle: Path) -> None:
    top_plist = app_bundle / "Contents" / "Info.plist"
    if not top_plist.is_file():
        raise SystemExit(f"Not an app bundle: {app_bundle}")
    patch_info_plist(top_plist, bundle_id=BUNDLE_ID)
    nested_plist = app_bundle / "Contents" / "Resources" / "WezTerm.app" / "Contents" / "Info.plist"
    if nested_plist.is_file():
        patch_info_plist(nested_plist, bundle_id=f"{BUNDLE_ID}.terminal")
        outer, nested = read_plist(top_plist), read_plist(nested_plist)
        for key in ("CFBundleShortVersionString", "CFBundleVersion"):
            if key in outer:
                nested[key] = outer[key]
        for key in NESTED_STRIP_PLIST_KEYS:
            nested.pop(key, None)
        nested.update(NESTED_FILE_ACCESS_DESCRIPTIONS)
        write_plist(nested_plist, nested)


def _iter_plist_strings(value: object, path: str = "") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(value, str):
        found.append((path, value))
    elif isinstance(value, dict):
        for key, item in value.items():
            if key == "CFBundleExecutable" and not path:
                continue
            subpath = f"{path}.{key}" if path else str(key)
            found.extend(_iter_plist_strings(item, subpath))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            found.extend(_iter_plist_strings(item, f"{path}[{idx}]"))
    return found


def assert_no_visible_wezterm_identity(app_bundle: Path) -> None:
    offenders: list[str] = []
    top_plist = app_bundle / "Contents" / "Info.plist"
    for sdef_path in sorted(app_bundle.rglob("*.sdef")):
        offenders.append(f"{sdef_path.relative_to(app_bundle)}:unexpected scripting definition")
    for plist_path in app_bundle.glob("Contents/**/Info.plist"):
        if plist_path.is_symlink():
            offenders.append(f"{plist_path.relative_to(app_bundle)}:symlinked Info.plist")
            continue
        try:
            payload = read_plist(plist_path)
        except (OSError, plistlib.InvalidFileException, ValueError) as exc:
            offenders.append(f"{plist_path.relative_to(app_bundle)}:unreadable Info.plist ({exc})")
            continue
        if not isinstance(payload, dict):
            offenders.append(f"{plist_path.relative_to(app_bundle)}:non-dictionary Info.plist")
            continue
        seen_paths: set[str] = set()
        for key in VISIBLE_PLIST_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and "wezterm" in value.casefold():
                offenders.append(f"{plist_path.relative_to(app_bundle)}:{key}={value}")
                seen_paths.add(key)
        for key_path, value in _iter_plist_strings(payload):
            if key_path not in seen_paths and "wezterm" in value.casefold():
                offenders.append(f"{plist_path.relative_to(app_bundle)}:{key_path}={value}")
        forbidden_keys = FORBIDDEN_PLIST_KEYS + (NESTED_STRIP_PLIST_KEYS if plist_path != top_plist else ())
        for key in forbidden_keys:
            if payload.get(key) not in (None, False, [], {}):
                offenders.append(f"{plist_path.relative_to(app_bundle)}:forbidden key {key}={payload.get(key)!r}")
    if offenders:
        joined = "\n".join(offenders)
        raise SystemExit(f"Visible WezTerm identity remains in packaged app:\n{joined}")


def find_app_bundle() -> Path:
    candidates = sorted(ROOT.glob("build/**/Exegesis.app"))
    if not candidates:
        raise SystemExit("Could not find build/**/Exegesis.app after Briefcase build.")
    return candidates[-1]


def main() -> int:
    parser = argparse.ArgumentParser(description="Patch packaged macOS app identity to Exegesis.")
    parser.add_argument("app_bundle", nargs="?", type=Path, help="Path to Exegesis.app; defaults to build/**/Exegesis.app")
    parser.add_argument("--copy-wezterm", action="store_true", help="Copy pinned WezTerm.app into Contents/Resources first.")
    parser.add_argument("--packaged-gui", type=Path, help="Install the source-built Exegesis terminal GUI.")
    args = parser.parse_args()
    app_bundle = (args.app_bundle or find_app_bundle()).resolve()
    if args.copy_wezterm:
        copy_wezterm_runtime(app_bundle)
    if args.packaged_gui:
        install_packaged_gui(app_bundle, args.packaged_gui)
    copy_icon_resources(app_bundle)
    patch_app_bundle(app_bundle)
    assert_no_visible_wezterm_identity(app_bundle)
    print(app_bundle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
