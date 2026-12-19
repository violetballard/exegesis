#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SQLITE_LEMBED_REPO="${SQLITE_LEMBED_REPO:-https://github.com/asg017/sqlite-lembed.git}"
SQLITE_LEMBED_REF="${SQLITE_LEMBED_REF:-$(python3 "$ROOT/scripts/release/release_pins.py" sqlite_lembed_revision)}"
BUILD_ROOT="${SQLITE_LEMBED_BUILD_ROOT:-$ROOT/.codex/build/sqlite-lembed-metal}"
REF_SLUG="${SQLITE_LEMBED_REF//[^[:alnum:]._-]/_}"
REF_SLUG="${REF_SLUG:0:12}"
SOURCE_DIR="${SQLITE_LEMBED_SOURCE_DIR:-$BUILD_ROOT/source-$REF_SLUG}"
BUILD_DIR="${SQLITE_LEMBED_CMAKE_BUILD_DIR:-$BUILD_ROOT/build-$REF_SLUG}"
DIST_DIR="${SQLITE_LEMBED_DIST_DIR:-$BUILD_ROOT/dist}"
OUTPUT="${SQLITE_LEMBED_OUTPUT:-$DIST_DIR/lembed0.dylib}"
NOMIC_MODEL="${EXEGESIS_NOMIC_Q8_GGUF:-$ROOT/.codex/shell/model_assets/cache/nomic-embed-text-v1.5.Q8_0.gguf}"
OVERLAY_HELPER="$ROOT/scripts/release/sqlite_lembed_overlay.py"
RUN_SMOKE=0

usage() {
  cat <<USAGE
Usage: $0 [--smoke] [--output PATH]

Build the Exegesis Apple Silicon Metal overlay for sqlite-lembed without
vendoring or forking sqlite-lembed. Source is cloned into .codex/build and
patched only inside that ignored checkout.

Options:
  --smoke       Also register the cached Nomic Q8 GGUF and prove sqlite-vec interop.
  --output PATH Copy the built extension to PATH instead of the default dist path.
  -h, --help    Show this help.

Environment:
  SQLITE_LEMBED_REPO          Upstream repository URL.
  SQLITE_LEMBED_REF           Upstream commit/tag/ref to build.
  SQLITE_LEMBED_BUILD_ROOT    Ignored build root. Defaults to .codex/build/sqlite-lembed-metal.
  EXEGESIS_NOMIC_Q8_GGUF      Nomic Q8 GGUF path used by --smoke.
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --smoke)
      RUN_SMOKE=1
      shift
      ;;
    --output)
      if [[ $# -lt 2 ]]; then
        echo "error: --output requires a path" >&2
        exit 2
      fi
      OUTPUT="$2"
      DIST_DIR="$(dirname "$OUTPUT")"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "error: sqlite-lembed Metal overlay currently requires macOS/Darwin" >&2
  exit 1
fi

if [[ "$(uname -m)" != "arm64" ]]; then
  echo "warning: building on $(uname -m); M5A target is Apple Silicon arm64" >&2
fi

require_command() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "error: required command not found: $1" >&2
    exit 1
  fi
}

require_command git
require_command cmake
require_command python3
require_command otool
require_command nm

mkdir -p "$BUILD_ROOT" "$DIST_DIR"

if [[ ! -d "$SOURCE_DIR/.git" ]]; then
  echo "Cloning sqlite-lembed $SQLITE_LEMBED_REF into $SOURCE_DIR"
  git clone --recurse-submodules "$SQLITE_LEMBED_REPO" "$SOURCE_DIR"
  git -C "$SOURCE_DIR" checkout "$SQLITE_LEMBED_REF"
  git -C "$SOURCE_DIR" submodule update --init --recursive
else
  actual_ref="$(git -C "$SOURCE_DIR" rev-parse HEAD)"
  expected_ref="$(git -C "$SOURCE_DIR" rev-parse "$SQLITE_LEMBED_REF^{commit}" 2>/dev/null || true)"
  if [[ -z "$expected_ref" || "$actual_ref" != "$expected_ref" ]]; then
    echo "error: existing source checkout is at $actual_ref, expected ${expected_ref:-$SQLITE_LEMBED_REF}" >&2
    echo "       remove $SOURCE_DIR or set SQLITE_LEMBED_BUILD_ROOT to a fresh path" >&2
    exit 1
  fi
  git -C "$SOURCE_DIR" submodule update --init --recursive
fi

if git -C "$SOURCE_DIR" submodule status --recursive | grep -q '^[+U-]' ||
   ! git -C "$SOURCE_DIR" submodule foreach --recursive --quiet 'test -z "$(git status --porcelain --untracked-files=all)"'; then
  echo "error: sqlite-lembed submodules do not match pinned gitlinks or have dirty working trees" >&2
  exit 1
fi

apply_overlay() {
  python3 "$OVERLAY_HELPER" overlay "$SOURCE_DIR"
}

generate_header() {
  python3 "$OVERLAY_HELPER" header "$SOURCE_DIR" "$SQLITE_LEMBED_REF"
}

apply_overlay
generate_header

cmake -Wno-dev -S "$SOURCE_DIR" -B "$BUILD_DIR" \
  -DCMAKE_BUILD_TYPE=Release \
  -DLLAMA_METAL=ON \
  -DLLAMA_METAL_EMBED_LIBRARY=ON \
  -DLLAMA_OPENMP=OFF \
  -DLLAMA_CCACHE=OFF \
  -DLLAMA_STATIC=ON \
  -DCMAKE_OSX_DEPLOYMENT_TARGET=11.0 \
  -DCMAKE_OSX_ARCHITECTURES=arm64

parallel_jobs="$(sysctl -n hw.ncpu 2>/dev/null || echo 4)"
cmake --build "$BUILD_DIR" -t sqlite_lembed --parallel "$parallel_jobs"

built_extension="$BUILD_DIR/lembed0.dylib"
if [[ ! -f "$built_extension" ]]; then
  built_extension="$(find "$BUILD_DIR" -name lembed0.dylib -type f -print -quit)"
fi
if [[ -z "${built_extension:-}" || ! -f "$built_extension" ]]; then
  echo "error: build completed but lembed0.dylib was not found under $BUILD_DIR" >&2
  exit 1
fi

mkdir -p "$(dirname "$OUTPUT")"
staged_output="$(mktemp "${OUTPUT}.stage.XXXXXX")"
trap 'rm -f "$staged_output"' EXIT
cp "$built_extension" "$staged_output"
chmod 755 "$staged_output"
# A new inode avoids stale macOS code-signature state for a previously loaded dylib.
mv -f "$staged_output" "$OUTPUT"
trap - EXIT

linked_libraries="$(otool -L "$OUTPUT")"
if ! grep -q "Metal.framework" <<<"$linked_libraries"; then
  echo "error: built extension is not linked to Metal.framework" >&2
  exit 1
fi
if ! grep -q "MetalKit.framework" <<<"$linked_libraries"; then
  echo "error: built extension is not linked to MetalKit.framework" >&2
  exit 1
fi
if ! grep -q "Accelerate.framework" <<<"$linked_libraries"; then
  echo "error: built extension is not linked to Accelerate.framework" >&2
  exit 1
fi
metal_symbols="$(nm "$OUTPUT")"
if ! grep -Eq '_OBJC_CLASS_\$_GGMLMetalClass|___ggml_metal_graph_compute' <<<"$metal_symbols"; then
  echo "error: built extension does not expose embedded ggml Metal compute symbols" >&2
  exit 1
fi

python3 "$OVERLAY_HELPER" load-proof "$OUTPUT"

# Record the commit the extension was built from; the release bundler checks it against the pin.
git -C "$SOURCE_DIR" rev-parse HEAD > "$OUTPUT.source-revision"

if [[ "$RUN_SMOKE" -eq 1 ]]; then
  if [[ ! -f "$NOMIC_MODEL" ]]; then
    echo "error: --smoke requires Nomic Q8 GGUF at $NOMIC_MODEL" >&2
    exit 1
  fi
  if ! command -v uv >/dev/null 2>&1; then
    echo "error: --smoke requires uv so sqlite-vec can be injected without host pollution" >&2
    exit 1
  fi

  python3 "$OVERLAY_HELPER" smoke "$OUTPUT" "$NOMIC_MODEL"
  uv run --no-project --with 'sqlite-vec==0.1.9' python "$OVERLAY_HELPER" vec-smoke "$OUTPUT" "$NOMIC_MODEL"
fi

echo "sqlite-lembed Metal overlay built: $OUTPUT"
