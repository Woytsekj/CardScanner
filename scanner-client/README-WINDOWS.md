# CardScanner Desktop for Windows

CardScanner now ships as a normal Windows x64 installer. It includes the application, Python runtime, Qt desktop libraries, OpenCV, CPU PyTorch/EasyOCR, and the English OCR model files.

## Requirements

- 64-bit Windows 10 or Windows 11.
- A USB webcam, built-in webcam, or Windows virtual camera.
- Internet access for CardScanner server sign-in and catalog synchronization.

**Python does not need to be installed.** The installer contains the Python runtime and all desktop dependencies. The CPU OCR engine works without a GPU driver. A future optional NVIDIA CUDA package can be offered separately; AMD ROCm is not supported by the Windows PyTorch build used for this universal installer.

## Install

1. Download `CardScanner-Setup-x64.exe` from the latest CardScanner release.
2. Double-click it. It installs into your Windows user profile and does not require administrator access.
3. Start **CardScanner Desktop** from the Start Menu.
4. Open **Settings**, enter your CardScanner server URL, select **Use Server**, and sign in with your own CardScanner account.

The portable alternative is `CardScanner-Desktop-Windows-x64.zip`. Extract the entire folder and run `CardScanner.exe`; keep the `_internal` directory beside it.

## Configuration and data

The installer creates a default environment file:

- `%APPDATA%\CardScanner\scanner.env` — optional server defaults, Cloudflare Access service token, OCR, and camera settings. The app reads this file safely as simple `KEY="value"` assignments; it does not execute PowerShell or shell code.
- `%LOCALAPPDATA%\CardScanner\` — printing catalog, prices, local inventory, Scryfall cache, offline scan queue, EasyOCR model cache, and account session cookie.
- `%LOCALAPPDATA%\Programs\CardScanner\` — installed application files.

The session file contains authentication cookies. Do not share the data directory or environment file. The installer and uninstaller leave user configuration, catalog files, model cache, and session data untouched so reinstalling does not erase them.

## Cameras

The camera dropdown probes Windows camera indexes through DirectShow and Media Foundation. Connect a webcam before launching, or press **Refresh cameras** after connecting it. Pick the correct camera from the dropdown if Windows exposes multiple devices or capture modes.

If the preview is black or the camera is missing:

- Close applications such as Teams, Discord, OBS, browser camera tabs, and vendor webcam utilities that may already own the camera.
- In Windows **Settings → Privacy & security → Camera**, allow desktop applications to access the camera.
- Try another camera entry in the dropdown.
- Restart CardScanner after changing camera permissions.

Normal DirectShow and Media Foundation virtual cameras are supported. The Android `scrcpy`/V4L2 loopback bridge is Linux-only; use the CardScanner mobile PWA for phone scanning on Windows.

## Troubleshooting

The app includes an opt-in **Debug mode** checkbox. Enable it before retrying sign-in or refreshing the camera, then use **Copy debug log** to capture diagnostic information. Review the log before sharing it.

If Windows SmartScreen reports that the publisher is unknown, that is because this initial installer is not code-signed. Download it only from the official CardScanner GitHub release. Code signing can be added once a signing certificate is available.

For card recognition issues, inspect the captured card and verify its printing before saving. OCR and perceptual-hash matching are suggestions, not proof of a correct identification.
