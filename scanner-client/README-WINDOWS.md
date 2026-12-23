# CardScanner Desktop for Windows

The Windows desktop client uses the same PySide6 interface, OCR engine, local printing catalog, and account-authenticated CardScanner APIs as the Linux client.

## Requirements

- 64-bit Windows 10 or Windows 11.
- 64-bit Python 3.11 or 3.12. During installation, enable **Add python.exe to PATH**. The launcher prefers the Python Install Manager's py launcher.
- A USB webcam, built-in webcam, or Windows virtual camera.
- Network access to your CardScanner server.

The desktop scanner runs on CPU without a GPU setup. A compatible NVIDIA CUDA/PyTorch installation can enable GPU OCR; AMD ROCm is Linux-only, so Windows AMD systems should use CPU mode. The Android phone-to-PC scrcpy/V4L2 bridge is Linux-only. For phone scanning on Windows, use the CardScanner mobile PWA in a browser instead.

## Install and launch

1. Install 64-bit Python 3.12 (3.11 is also supported) from https://www.python.org/downloads/windows/.
2. Download and extract CardScanner-Desktop-Windows-x64.zip to a folder you own, such as Documents\CardScanner.
3. Double-click start_scanner.bat.
4. On first launch, the PowerShell launcher creates a private per-user Python environment and installs the dependencies. This can take several minutes and requires internet access. Later launches reuse the environment and only update dependencies when the requirements file changes.
5. Open **Settings** in CardScanner, enter your server URL, choose **Use Server**, and sign in with your normal CardScanner account.

You do not need administrator privileges to install the Python environment or run the scanner.

If Windows blocks the script because of its execution policy, use the included start_scanner.bat; it starts PowerShell with a process-scoped Bypass policy and does not change your machine-wide execution policy.

## Configuration and data

On first launch, the client creates:

- %APPDATA%\CardScanner\scanner.env.ps1 — local PowerShell configuration.
- %LOCALAPPDATA%\CardScanner\data\ — printing hashes, prices, local inventory, Scryfall cache, offline scan queue, and account session cookies.
- %LOCALAPPDATA%\CardScanner\venv\ — the managed Python environment.

Edit scanner.env.ps1 to set MTG_SERVER_URL or optional Cloudflare Access service-token values. The preferred workflow is to configure the server URL in the app and sign in using your own CardScanner account. Never share the populated config or the local data directory: session files contain authentication cookies.

## Cameras

The camera dropdown probes camera indexes through Windows DirectShow and Media Foundation. Connect a webcam before launching, or press **Refresh cameras** after connecting it. Use the dropdown to choose the correct camera if Windows exposes multiple devices.

If the preview is black or the camera is missing:

- Close apps such as Teams, Discord, OBS, browser camera tabs, or vendor camera utilities that may already be using it.
- In Windows **Settings → Privacy & security → Camera**, allow desktop apps to access the camera.
- Try another camera entry in the dropdown. Some USB cameras expose more than one capture mode.
- Restart CardScanner after changing camera permissions.

Virtual cameras are supported when they expose a normal DirectShow or Media Foundation capture device. The Linux scrcpy/V4L2 setup instructions do not apply on Windows.

## Troubleshooting

The launcher writes dependency installation and startup errors to the PowerShell window. Enable **Debug mode** in CardScanner before refreshing the camera or signing in to collect additional diagnostics.

If dependency installation fails, confirm Python 3.11/3.12 x64 is installed and that the computer can reach PyPI. You can retry by running start_scanner.bat again. To force a full dependency reinstall, close CardScanner and delete %LOCALAPPDATA%\CardScanner\venv; the next launch recreates it.

For issues with card recognition, inspect the captured card and confirm the printing before saving. The pHash/OCR system is an aid, not a guarantee.
