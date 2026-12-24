# -*- mode: python ; coding: utf-8 -*-
"""Standalone CardScanner build shared by Windows installers and Linux AppImage.

Set CARD_SCANNER_BUILD_VARIANT=lite to omit EasyOCR/PyTorch entirely. The Lite
runtime hook sets MTG_SCANNER_DISABLE_OCR before Scanner imports scanner_engine.
"""

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, copy_metadata

SCANNER_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SCANNER_DIR.parent
MODEL_DIR = REPO_ROOT / "build" / "packaging" / "easyocr-models"
LITE_BUILD = os.environ.get("CARD_SCANNER_BUILD_VARIANT", "full").strip().casefold() == "lite"

datas = []
binaries = []
hiddenimports = []

packages = [
    "cv2",
    "PySide6",
    "numpy",
    "PIL",
    "imagehash",
    "thefuzz",
    "rapidfuzz",
]
if not LITE_BUILD:
    packages += ["easyocr", "torch", "torchvision"]

# These packages load modules and native libraries dynamically. Collecting
# their package data and binaries avoids relying on the build host at runtime.
for package in packages:
    package_datas, package_binaries, package_hiddenimports = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hiddenimports
    try:
        datas += copy_metadata(package)
    except Exception:
        pass

# Qt can load EGL dynamically at runtime, so PyInstaller may not discover the
# system EGL loader by following ELF dependencies. Include it explicitly in
# Linux builds; PyInstaller will also analyze its linked dependencies.
if sys.platform == "linux":
    import glob

    egl_candidates = [
        Path("/usr/lib64/libEGL.so.1"),
        Path("/usr/lib/x86_64-linux-gnu/libEGL.so.1"),
        Path("/lib/x86_64-linux-gnu/libEGL.so.1"),
        Path("/usr/lib/libEGL.so.1"),
        *[Path(item) for item in glob.glob("/usr/lib/*/libEGL.so.1")],
        *[Path(item) for item in glob.glob("/lib/*/libEGL.so.1")],
    ]
    egl_library = next((candidate for candidate in egl_candidates if candidate.is_file()), None)
    if egl_library is None:
        raise SystemExit(
            "The Linux build requires libEGL.so.1. Install the EGL runtime package "
            "before running PyInstaller."
        )
    binaries.append((str(egl_library), "."))

VERSION_FILE = SCANNER_DIR / "VERSION"
if VERSION_FILE.is_file():
    datas.append((str(VERSION_FILE), "."))

runtime_hooks = []
excludes = []
if LITE_BUILD:
    runtime_hooks.append(str(SCANNER_DIR / "pyinstaller_lite_runtime_hook.py"))
    excludes += ["easyocr", "torch", "torchvision", "torchaudio", "torchgen", "triton"]
else:
    if not MODEL_DIR.is_dir():
        raise SystemExit(
            "EasyOCR models are missing. Run the model-download step before PyInstaller."
        )
    model_files = [path for path in MODEL_DIR.iterdir() if path.is_file()]
    if not model_files:
        raise SystemExit(f"No EasyOCR model files found in {MODEL_DIR}")
    for model_file in model_files:
        datas.append((str(model_file), "easyocr_models"))

a = Analysis(
    [str(SCANNER_DIR / "Scanner.py")],
    pathex=[str(SCANNER_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=runtime_hooks,
    excludes=excludes,
    noarchive=False,
    optimize=1,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CardScanner",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="CardScanner",
)
