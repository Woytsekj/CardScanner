"""PyInstaller runtime hook for the PyTorch-free CardScanner Lite edition."""
import os

os.environ["MTG_SCANNER_DISABLE_OCR"] = "1"
os.environ["MTG_SCANNER_BUILD_VARIANT"] = "lite"
