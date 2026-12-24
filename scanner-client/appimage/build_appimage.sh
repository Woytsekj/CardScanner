#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SCANNER_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd -- "$SCANNER_DIR/.." && pwd)"
BUILD_ROOT="${APPIMAGE_BUILD_DIR:-$REPO_ROOT/build/appimage}"
OUTPUT_DIR="${APPIMAGE_OUTPUT_DIR:-$REPO_ROOT/dist}"
FROZEN_DIR="${APPIMAGE_FROZEN_DIR:-$REPO_ROOT/dist/linux/CardScanner}"
APPDIR="$BUILD_ROOT/CardScanner.AppDir"
OUTPUT_FILE="$OUTPUT_DIR/CardScanner-Desktop-x86_64.AppImage"
SOURCE_BUNDLE="$APPDIR/usr/share/cardscanner/scanner-client"

if [ ! -x "$FROZEN_DIR/CardScanner" ]; then
    echo "Missing frozen Linux desktop build: $FROZEN_DIR/CardScanner" >&2
    echo "Build it first with scanner-client/CardScanner.spec." >&2
    exit 1
fi

mkdir -p "$BUILD_ROOT" "$OUTPUT_DIR"
rm -rf "$APPDIR"
mkdir -p \
    "$APPDIR/usr/bin" \
    "$APPDIR/usr/share/applications" \
    "$APPDIR/usr/share/metainfo" \
    "$SOURCE_BUNDLE"

install -m 0755 "$SCRIPT_DIR/AppRun" "$APPDIR/AppRun"
# AppImage integration reads the desktop entry from the AppDir root, while
# AppStream also needs the same desktop ID installed under usr/share/applications.
install -m 0644 "$SCRIPT_DIR/cardscanner.desktop" "$APPDIR/cardscanner.desktop"
install -m 0644 "$SCRIPT_DIR/cardscanner.desktop" \
    "$APPDIR/usr/share/applications/cardscanner.desktop"
install -m 0644 "$SCRIPT_DIR/cardscanner.svg" "$APPDIR/cardscanner.svg"
# Keep the metainfo filename aligned with its reverse-DNS component ID.
install -m 0644 "$SCRIPT_DIR/io.github.woytsekj.cardscanner.metainfo.xml" \
    "$APPDIR/usr/share/metainfo/io.github.woytsekj.cardscanner.metainfo.xml"
rsvg-convert --width 256 --height 256 --output "$APPDIR/cardscanner.png" "$SCRIPT_DIR/cardscanner.svg"
ln -s cardscanner.png "$APPDIR/.DirIcon"

# The executable folder contains Python, Qt, Torch, OpenCV and their runtime
# libraries. It is built against the manylinux_2_28/glibc 2.28 baseline.
cp -a "$FROZEN_DIR/." "$APPDIR/usr/bin/"

# Keep the original sources inside the image only for an explicitly configured
# host Python/ROCm override. Normal launches use the self-contained binary.
for filename in Scanner.py scanner_engine.py scanner_tracking.py VERSION README.md README_GPU.md; do
    install -m 0644 "$SCANNER_DIR/$filename" "$SOURCE_BUNDLE/$filename"
done
install -m 0644 "$SCANNER_DIR/scanner.env.example" "$SOURCE_BUNDLE/scanner.env.example"
if [ -d "$FROZEN_DIR/_internal/easyocr_models" ]; then
    cp -a "$FROZEN_DIR/_internal/easyocr_models" "$SOURCE_BUNDLE/easyocr_models"
fi

BUILD_COMMIT="${GITHUB_SHA:-}"
if [ -z "$BUILD_COMMIT" ]; then
    BUILD_COMMIT="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo local)"
fi
BUILD_COMMIT="${BUILD_COMMIT:0:12}"
BUILD_REF="${GITHUB_REF_NAME:-local}"
printf 'Commit: %s\nRef: %s\n' "$BUILD_COMMIT" "$BUILD_REF" \
    > "$SOURCE_BUNDLE/BUILD_INFO"
chmod 0644 "$SOURCE_BUNDLE/BUILD_INFO"

if [ -n "${APPIMAGETOOL:-}" ]; then
    APPIMAGETOOL_BIN="$APPIMAGETOOL"
elif command -v appimagetool >/dev/null 2>&1; then
    APPIMAGETOOL_BIN="$(command -v appimagetool)"
else
    APPIMAGETOOL_BIN="$BUILD_ROOT/appimagetool-x86_64.AppImage"
    if [ ! -x "$APPIMAGETOOL_BIN" ]; then
        curl --fail --location --retry 3 \
            "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage" \
            --output "$APPIMAGETOOL_BIN"
        chmod 0755 "$APPIMAGETOOL_BIN"
    fi
fi

rm -f "$OUTPUT_FILE"
ARCH=x86_64 APPIMAGE_EXTRACT_AND_RUN=1 "$APPIMAGETOOL_BIN" "$APPDIR" "$OUTPUT_FILE"
chmod 0755 "$OUTPUT_FILE"

echo "Built: $OUTPUT_FILE"
file "$OUTPUT_FILE"
du -h "$OUTPUT_FILE"
