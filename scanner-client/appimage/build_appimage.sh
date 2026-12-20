#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SCANNER_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd -- "$SCANNER_DIR/.." && pwd)"
BUILD_ROOT="${APPIMAGE_BUILD_DIR:-$REPO_ROOT/build/appimage}"
OUTPUT_DIR="${APPIMAGE_OUTPUT_DIR:-$REPO_ROOT/dist}"
APPDIR="$BUILD_ROOT/CardScanner.AppDir"
OUTPUT_FILE="$OUTPUT_DIR/CardScanner-Desktop-x86_64.AppImage"

mkdir -p "$BUILD_ROOT" "$OUTPUT_DIR"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/share/cardscanner/scanner-client"

install -m 0755 "$SCRIPT_DIR/AppRun" "$APPDIR/AppRun"
install -m 0644 "$SCRIPT_DIR/cardscanner.desktop" "$APPDIR/cardscanner.desktop"
install -m 0644 "$SCRIPT_DIR/cardscanner.svg" "$APPDIR/cardscanner.svg"
rsvg-convert --width 256 --height 256 --output "$APPDIR/cardscanner.png" "$SCRIPT_DIR/cardscanner.svg"
ln -s cardscanner.png "$APPDIR/.DirIcon"

# Ship the desktop client and its launch/configuration helpers, but not mutable
# databases, credentials, or machine-specific scanner.env.fish files.
for filename in \
    Scanner.py \
    scanner_engine.py \
    scanner_tracking.py \
    camera_probe.py \
    start_scanner.fish \
    scanner.env.fish.example \
    scanner_requirements.txt \
    README.md \
    README_GPU.md \
    setup_phone_camera.fish \
    check_ocr_gpu.fish; do
    install -m 0644 "$SCANNER_DIR/$filename" "$APPDIR/usr/share/cardscanner/scanner-client/$filename"
done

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
