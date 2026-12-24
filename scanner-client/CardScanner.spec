# -*- mode: python ; coding: utf-8 -*-
"""Standalone CardScanner build shared by Windows installer and Linux AppImage."""

from pathlib import Path

from PyInstaller.utils.hooks import collect_all, copy_metadata

SCANNER_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCANNER_DIR.parent
MODEL_DIR = REPO_ROOT / "build" / "packaging" / "easyocr-models"

datas = []
binaries = []
hiddenimports = []

# These packages load modules and native libraries dynamically. Collecting
# their package data and binaries prevents a developer's environment from
# accidentally supplying dependencies missing on a clean client machine.
for package in (
    "easyocr",
    "torch",
    "torchvision",
    "cv2",
    "PySide6",
    "numpy",
    "PIL",
    "imagehash",
    "thefuzz",
    "rapidfuzz",
):
    package_datas, package_binaries, package_hiddenimports = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hiddenimports
    try:
        datas += copy_metadata(package)
    except Exception:
        pass

VERSION_FILE = SCANNER_DIR / "VERSION"
if VERSION_FILE.is_file():
    datas.append((str(VERSION_FILE), "."))

if not MODEL_DIR.is_dir():
    raise SystemExit(
        "EasyOCR models are missing. Run the model-download step before PyInstaller."
    )

model_files = [path for path in MODEL_DIR.iterdir() if path.is_file()]
if not model_files:
    raise SystemExit(f"No EasyOCR model files were downloaded into {MODEL_DIR}")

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
    runtime_hooks=[],
    excludes=[],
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
