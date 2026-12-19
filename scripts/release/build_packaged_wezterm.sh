#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BUILD_ROOT="${EXEGESIS_WEZTERM_BUILD_ROOT:-$ROOT/.codex/build/packaged-wezterm}"
SOURCE="$BUILD_ROOT/source"
TAG="$(python3 "$ROOT/scripts/release/release_pins.py" wezterm_tag)"
REVISION="$(python3 "$ROOT/scripts/release/release_pins.py" wezterm_revision)"
PATCH="$ROOT/scripts/release/wezterm-exegesis-menu.patch"

if [[ "$(uname -s):$(uname -m)" != Darwin:arm64 ]]; then
  echo "The packaged terminal build requires Apple Silicon macOS." >&2
  exit 1
fi
if ! command -v cargo >/dev/null || ! command -v rustc >/dev/null ||
   [[ "$(rustc --version)" != 'rustc 1.79.0 '* ]]; then
  echo "Put Rust 1.79.0 (cargo and rustc) on PATH to build the pinned packaged terminal." >&2
  exit 1
fi

mkdir -p "$BUILD_ROOT"
if [[ ! -d "$SOURCE/.git" ]]; then
  # The release driver captures stdout as the executable path.
  git clone --depth 1 --branch "$TAG" --recurse-submodules --shallow-submodules \
    https://github.com/wezterm/wezterm.git "$SOURCE" >&2
fi
if [[ "$(git -C "$SOURCE" rev-parse HEAD)" != "$REVISION" ]] ||
   git -C "$SOURCE" submodule status --recursive | grep -q '^[+U-]' ||
   ! git -C "$SOURCE" submodule foreach --recursive --quiet 'test -z "$(git status --porcelain --untracked-files=all)"'; then
  echo "Packaged terminal checkout or submodules do not match the pinned revision." >&2
  exit 1
fi
if [[ -z "$(git -C "$SOURCE" status --porcelain --untracked-files=all)" ]]; then
  git -C "$SOURCE" apply "$PATCH"
fi
if [[ -n "$(git -C "$SOURCE" ls-files --others --exclude-standard)" ]] ||
   ! git -C "$SOURCE" -c diff.suppressBlankEmpty=true diff --binary --no-ext-diff HEAD | cmp -s "$PATCH" -; then
  echo "Packaged terminal checkout does not match the Exegesis menu patch; use a fresh build directory." >&2
  exit 1
fi

cd "$SOURCE"
export CARGO_NET_GIT_FETCH_WITH_CLI=true
export MACOSX_DEPLOYMENT_TARGET=11.0
export CARGO_TARGET_DIR="$SOURCE/target"
cargo build --locked --release --bin wezterm-gui >&2
printf '%s\n' "$SOURCE/target/release/wezterm-gui"
