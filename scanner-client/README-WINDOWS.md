# CardScanner Desktop for Windows

CardScanner offers two Windows x64 installers. Both are standalone applications and include their own Python runtime, Qt desktop libraries, OpenCV, and native camera support.

## Choose your edition

### Full OCR — recommended

Download CardScanner-Setup-x64.exe.

Includes CPU PyTorch, EasyOCR, and the English OCR models. It automatically reads card names and attempts to read set codes and collector numbers, then ranks local printings using text and artwork hashes. This is the full desktop scanner experience.

The installer is larger because PyTorch and its runtime libraries are substantial. It uses CPU inference by default and does not require a GPU or a CUDA driver.

### Lite — no PyTorch

Download CardScanner-Lite-Setup-x64.exe.

Does not include PyTorch, torchvision, or EasyOCR. The application still opens the camera, computes artwork hashes, searches the local printing catalog, and supports manual card-name/set/collector search and review. A visually matched candidate is only a suggestion and must be confirmed.

Lite does not automatically read card names, set codes, or collector numbers from the image. Choose Full OCR when you want automatic text recognition.

Both editions install side by side in separate folders and create separate Start Menu shortcuts. They share the user's CardScanner configuration, local catalog, price data, and login session.

## Requirements

- 64-bit Windows 10 or Windows 11.
- A USB webcam, built-in webcam, or Windows virtual camera.
- Internet access for CardScanner server sign-in and catalog synchronization.

Python does not need to be installed. Both installers bundle Python and their respective dependencies. Administrator privileges are not required.

## Install

1. Download either CardScanner-Setup-x64.exe (Full OCR) or CardScanner-Lite-Setup-x64.exe (Lite).
2. Double-click the installer. It installs into your Windows user profile.
3. Start CardScanner Desktop or CardScanner Lite from the Start Menu.
4. Open Settings, enter your CardScanner server URL, select Use Server, and sign in with your own CardScanner account.

The portable full-OCR alternative is CardScanner-Desktop-Windows-x64.zip. Extract the entire folder and run CardScanner.exe; keep the _internal directory beside it.

## Configuration and data

The installers create a default environment file:

- %APPDATA%\CardScanner\scanner.env — optional server defaults, Cloudflare Access service token, OCR, and camera settings. The app reads this file safely as simple KEY="value" assignments; it does not execute PowerShell or shell code.
- %LOCALAPPDATA%\CardScanner\ — printing catalog, prices, local inventory, Scryfall cache, offline scan queue, EasyOCR model cache (Full OCR only), and account session cookie.
- %LOCALAPPDATA%\Programs\CardScanner\ and %LOCALAPPDATA%\Programs\CardScanner Lite\ — installed application files.

The session file contains authentication cookies. Do not share the data directory or environment file. Uninstalling either edition leaves user configuration, catalog files, model cache, and session data untouched.

## Cameras

The camera dropdown probes Windows camera indexes through DirectShow and Media Foundation. Connect a webcam before launching, or press Refresh cameras after connecting it. Pick the correct camera from the dropdown if Windows exposes multiple devices or capture modes.

If the preview is black or the camera is missing:

- Close applications such as Teams, Discord, OBS, browser camera tabs, and vendor webcam utilities that may already own the camera.
- In Windows Settings → Privacy & security → Camera, allow desktop applications to access the camera.
- Try another camera entry in the dropdown.
- Restart CardScanner after changing camera permissions.

Normal DirectShow and Media Foundation virtual cameras are supported. The Android scrcpy/V4L2 loopback bridge is Linux-only; use the CardScanner mobile PWA for phone scanning on Windows.

## Troubleshooting

The app includes an opt-in Debug mode checkbox. Enable it before retrying sign-in or refreshing the camera, then use Copy debug log to capture diagnostic information. Review the log before sharing it.

If Windows SmartScreen reports that the publisher is unknown, that is because the initial installers are not code-signed. Download them only from the official CardScanner GitHub release. Code signing can be added once a signing certificate is available.

For card recognition issues, inspect the captured card and verify its printing before saving. OCR and perceptual-hash matching are suggestions, not proof of a correct identification.
