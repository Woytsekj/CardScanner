# ⚠️ This is vibe coded AF. Use at your own risk.

This client was built with heavy AI-assisted (“vibe-coded”) development. It may contain bugs, misread cards, mishandle camera devices, or fail on some hardware/software combinations. **Use it at your own risk.** Verify scan results before changing your inventory, and back up your server database before bulk operations.

# MTG Scanner Client v39

A standalone desktop scanner client for the [CardScanner MTG inventory server](https://github.com/Woytsekj/CardScanner). It captures card images, detects card boundaries, uses OCR/image matching to identify cards, and communicates with the server through its dedicated scanner API.

The client is kept separate from the web application so it can be installed and updated independently.

## What is included

- `Scanner.py` — desktop scanning interface.
- `scanner_engine.py` — card detection, image processing, OCR, and matching logic.
- `start_scanner.fish` — desktop launcher; uses the desktop's default webcam by default. The legacy phone-to-PC stream is optional.
- `setup_phone_camera.fish` — helper for the optional legacy phone camera / loopback device.
- `mobile-app/` — installable Android-friendly PWA; uses the phone's own camera, zoom controls, continuous capture workflow, and OCR-assisted set/collector-aware printing search. It does not require a USB/scrcpy connection and is not a native APK.
- `camera_probe.py` — checks whether a video device is delivering frames.
- `check_ocr_gpu.fish` — checks whether the current PyTorch environment can use CUDA/ROCm.
- `scanner.env.fish.example` — example local configuration.
- `scanner_requirements.txt` — Python dependencies.
- `README_GPU.md` — additional notes for OCR GPU acceleration.

## Compatibility notes

The desktop scanner supports Linux and Windows. Linux source checkouts use the Fish launcher and V4L2 camera devices; the AppImage is self-contained and does not require Fish or host Python. Windows has a standalone EXE installer and probes native DirectShow / Media Foundation camera indexes. The optional `scrcpy` + `v4l2loopback` phone-to-PC camera bridge remains Linux-only. On Windows, use a built-in/USB/virtual webcam or the mobile PWA for phone scanning.

The desktop scanner is based on the v36 detector path, with a conservative rotated-rectangle fallback for rounded card corners when normal quadrilateral detection fails. The mobile PWA intentionally uses a lighter camera + OCR + exact-printing-confirmation workflow rather than running the desktop image-hash matching engine in a phone browser. Results will depend on lighting, focus, card sleeves, camera angle, and the card itself. No recognition result should be treated as guaranteed.

## Requirements

- The standalone Windows installer and Linux AppImage include their Python runtimes; no system Python installation is required for those packages.
- Python 3.11 or 3.12 and Fish are required only when running a Linux/Windows source checkout with the developer launchers.
- The AppImage targets x86-64 Linux distributions using glibc 2.28 or newer. Alpine/musl is not supported by this build. Its package includes the EGL/OpenGL dispatch libraries needed by Qt; actual graphics drivers remain supplied by the host system.
- Packages listed in `scanner_requirements.txt` (includes OpenCV, ImageHash, Pillow, EasyOCR, NumPy, TheFuzz, Requests, and PySide6).
- Network access to the MTG Scanner server.
- An active CardScanner account linked to an active collection/person. A shared scanner API key is no longer required.
- For legacy phone-camera bridge mode only: Android phone, `scrcpy`, `v4l2loopback`, and a usable V4L2 device.
- For mobile PWA: deploy the full repository behind HTTPS and Cloudflare Access. The current Flask app serves the PWA and its authenticated routes; setup is documented in [`SERVER_INTEGRATION.md`](SERVER_INTEGRATION.md).
- Optional GPU acceleration: a compatible PyTorch build and matching GPU runtime. CPU mode may be used if GPU acceleration is unavailable.

## Installation (Windows)

Choose either `CardScanner-Setup-x64.exe` (Full OCR, includes CPU PyTorch/EasyOCR) or `CardScanner-Lite-Setup-x64.exe` (no PyTorch/EasyOCR; camera artwork matching and manual catalog search only). Both are standalone, bundle Python, and install without administrator privileges. The portable full-OCR alternative is `CardScanner-Desktop-Windows-x64.zip`. See [README-WINDOWS.md](README-WINDOWS.md) for the feature comparison and setup details.

## Installation (Linux / Fish)

From the repository root:

```bash
cd scanner-client
```

Install system tools using your distribution's package manager. Package names and kernel module setup differ by distribution. For phone-camera mode, install `scrcpy`, V4L2 utilities, and a `v4l2loopback` module compatible with your running kernel.

Create a virtual environment and install Python dependencies:

```bash
python -m venv .venv
source .venv/bin/activate.fish
python -m pip install --upgrade pip
python -m pip install -r scanner_requirements.txt
```

If your system's Fish activation script is unavailable, activate the environment using the shell-specific method for your environment, or run `.venv/bin/python -m pip ...` directly.

## AppImage (Linux x86_64) and Windows EXE installer

The desktop release workflow builds a self-contained Linux AppImage and two standalone Windows installers. `CardScanner-Setup-x64.exe` bundles Python, Qt, OpenCV, CPU PyTorch/EasyOCR, and OCR model weights for full automatic recognition. `CardScanner-Lite-Setup-x64.exe` omits PyTorch and EasyOCR; it keeps the camera, artwork matching, and manual catalog search but does not automatically read card text. `CardScanner-Desktop-Windows-x64.zip` is the portable full-OCR folder build. Nightly and tagged releases publish both installers and the portable ZIP.

The AppImage contains the frozen desktop app and its Python/Qt/OpenCV/CPU OCR runtime. It is built in the PyPA manylinux 2.28 environment and uses the PySide6 6.9.3 Linux wheel, targeting x86-64 glibc 2.28 or newer. It does not require Fish, system Python, or preinstalled Python packages. It still relies on the host Linux kernel, graphics stack, camera drivers, and glibc; AppImage launch also normally uses FUSE 2. If FUSE is unavailable, try `APPIMAGE_EXTRACT_AND_RUN=1 ./CardScanner-Desktop-x86_64.AppImage`.

The portable AppImage uses CPU inference by default for broad compatibility. GPU libraries are intentionally not bundled because CUDA/ROCm must match the host driver and runtime. Users with a compatible ROCm or CUDA Python environment can set `MTG_SCANNER_PYTHON` in the AppImage config to opt into that external environment.

Make it executable and launch it:

```bash
chmod +x CardScanner-Desktop-x86_64.AppImage
./CardScanner-Desktop-x86_64.AppImage
```

On first launch, the AppImage creates `~/.config/cardscanner-desktop/scanner.env`. Edit this POSIX `KEY="value"` file for the server URL, optional Cloudflare Access settings, or an external GPU-enabled Python path. Existing `scanner.env.fish` settings from older AppImages are migrated automatically. Mutable catalog files, local inventory, OCR model cache, Scryfall cache, session cookie, and offline queues are stored under `~/.local/share/cardscanner-desktop/`; launch diagnostics are written to `~/.local/state/cardscanner-desktop/scanner.log`. These files survive AppImage upgrades or replacement.

## Configure the server connection

Create a local config from the example:

```bash
cp scanner.env.fish.example scanner.env.fish
```

Edit `scanner.env.fish` and set at least:

```fish
set -gx MTG_SERVER_URL "https://YOUR-CARDS-HOST"
set -gx MTG_SCANNER_DEVICE "your-computer-name"
set -gx MTG_OCR_GPU "auto"
set -gx MTG_VIDEO_SOURCE "0"
set -gx MTG_SCRCPY_CAMERA "0"
```

Use the actual server URL that is reachable from the scanner computer. For LAN-only access, use your server's LAN address. For remote access, use your secured endpoint and configure any required Cloudflare Access service-token values supported by the client. This value is the startup default; the desktop app also has a **Server URL** selector and **Use Server** button so you can switch environments without editing this file. The selected URL and recent server profiles are remembered in the desktop app settings. Leave the URL blank to use local-only mode.

**Account sign-in:** Launch the desktop scanner and press **Sign in to CardScanner**. Enter your normal CardScanner username and password. The desktop scanner uses the same session-authenticated options, pricing, scan-write, and catalog-sync APIs as the mobile scanner. Server-side permissions restrict each account to its authorized collection; vendor-only accounts cannot use the card scanner.

The desktop client saves the signed Flask session cookie and CSRF token with owner-only file permissions under `~/.local/share/cardscanner-desktop/` (or beside the base path configured by `MTG_SCANNER_SESSION_FILE`). Session files are scoped to the normalized server URL, so development and production logins are kept separate. It never saves your password. A session can expire; sign in again when prompted. Use **Sign out** when finished. Shared scanner API keys are not supported. Offline queue entries also record their originating server and account; they are replayed only when both match the currently selected server and signed-in account.

The example also includes optional camera settings and local-only fallback owner names. When a server URL is configured, the scanner will not silently save scans into a local inventory or invent owner choices if you are signed out.

### Server data synchronization

The desktop client checks the **currently selected server** for updated data on startup after restoring that server's saved account session (set `MTG_SCANNER_SYNC_ON_STARTUP=0` to disable this). Use **Sync Server Data** in the application to check on demand. Both the manifest and file downloads require the signed-in CardScanner account session. Synchronization does not require SSH or a database password.

The selected server publishes an authenticated manifest for `mtg_art_hashes.db` and `tcg_prices.json`. The client compares SHA256 hashes and downloads only changed files. Downloads are staged beside the local file, checksum-verified, schema/JSON-validated, and atomically replaced. An interrupted or invalid download leaves the previous local copy untouched. The local files remain usable when the server is offline.

The art catalog download is a consistent SQLite snapshot of the selected server's `mtg_art_hashes.db`, including committed WAL contents. The manifest reports its file modification time, printing row count, and non-empty image-hash count. The export is a snapshot of the existing catalog, not a generator: the server must still have a process that builds/refreshes image hashes. The current repository does not include a scheduled art-hash rebuild job. TCGCSV prices continue to be refreshed by the server's existing updater.

### Desktop sign-in diagnostics

The sign-in dialog includes a password visibility toggle. The desktop scanner also provides an opt-in **Debug mode** checkbox below the connection status. Enable it before selecting a server or signing in to see timestamped server-selection, saved-session validation, login redirect, authenticated scanner API, and catalog-sync events in the in-app log and launch terminal.

Debug output uses fixed event names and allowlisted diagnostic fields. It omits passwords, MFA/recovery codes, cookies, CSRF tokens, API keys, authorization values, usernames, OCR text, card names, arbitrary response bodies, and exception messages. It may include a validated server host, fixed request-route labels, HTTP status/redirect counts, camera dimensions, OCR confidence scores, and bounded operation counts. Review the log before sharing it, and never share credentials or session files.

### Desktop Card Review and manual entry

The desktop **Card Review** sidebar is used for both scanned cards and manual entry. After a scan, it shows the title OCR result and any set-code / collector-number guesses read from the card footer. The printing list updates as the editable name, set, and collector fields change. While the scanner is idle, type a card name in the same sidebar to search manually; there is no separate Manual Add dialog.

For cards scanned by the camera, the sidebar ranks local printing results using:
- Card-name search results.
- Set-code and collector-number agreement with OCR (or explicit operator edits).
- Perceptual-hash distance between a few lightly inset views of the captured, perspective-corrected card and the catalog's stored whole-card pHash.

The pHash distance is supporting evidence, not proof of a printing. Remote Scryfall results that are not present in the local hash catalog show that a local artwork hash is unavailable. Select a result to preview its printing image, then verify its name, set, collector number, finish, and quantity before saving.

## Camera setup

### Android camera (recommended: mobile PWA)

1. Deploy the full repository and put the hostname/path behind a Cloudflare Access policy limited to you and invited friends.
2. On the phone, open `https://YOUR-CARDS-HOST/scanner/mobile/`, sign in through Cloudflare Access and CardScanner, then use the browser menu's **Install app** or **Add to Home screen** option.
3. Allow camera access, use the zoom slider/buttons to frame the card, and leave Continuous scan enabled to keep the camera running between cards. Capture prompts OCR and searches printings; verify the set code and collector number before saving. Queries can include a collector number and set code (for example `Forest 304 C21`) or use the optional Set code filter. No cable, `scrcpy`, loopback device, or PC camera stream is needed.
4. Review the OCR name, choose the exact Scryfall printing, select the account person/location, set normal/foil and vending, and save.

The PWA uses session-authenticated routes served by the main Flask application and an injected per-session CSRF token. It intentionally does not embed the scanner API key or a Cloudflare service-token secret.

### Optional legacy phone-to-PC camera bridge

If you still want the desktop PySide6 scanner to use the phone as its camera, explicitly set `MTG_SCRCPY_CAMERA=1`, configure `MTG_VIDEO_SOURCE` and `MTG_V4L2_DEVICE` (example `/dev/video9` / `9`), and run `./setup_phone_camera.fish` if needed. The launcher attempts to start `scrcpy` and checks that frames are available. Kernel module setup may require administrator privileges and matching kernel headers.

### Desktop camera sources

The desktop app includes a **Camera source** dropdown and **Refresh cameras** button. Linux lists V4L2 devices (using their system device names and `/dev/videoN` paths). Windows probes camera indexes through DirectShow and Media Foundation and remembers the backend that successfully delivered a frame. The app switches the live preview when a different camera is selected and remembers the last selection for the next launch. Connect or start a camera stream, then use **Refresh cameras** if it was not present when the app opened.

By default, `start_scanner.fish` uses camera index `0` when `MTG_VIDEO_SOURCE` is not set. Set `MTG_VIDEO_SOURCE` to a device path such as `/dev/video2` if needed and ensure the device is readable by your user. When legacy phone-camera mode is enabled, the launcher automatically uses the configured scrcpy V4L2 node (for example `/dev/video9`) instead of an old `0` setting. The dropdown can still be used to switch to another camera while the app is open.

## Launch

From `scanner-client/`, run:

```fish
./start_scanner.fish
```

The launcher sources `scanner.env.fish` if present, chooses the available project/active Python interpreter, checks for core dependencies, and (when phone-camera mode is enabled) starts the camera stream before launching `Scanner.py`.

If the script is not executable:

```bash
chmod +x start_scanner.fish setup_phone_camera.fish check_ocr_gpu.fish
```

You can also run the GUI directly with the Python interpreter from the virtual environment:

```bash
.venv/bin/python Scanner.py
```

Direct launch does not perform the same phone-camera startup/cleanup steps as the launcher.

## OCR GPU acceleration

GPU acceleration is optional. The client attempts to detect supported CUDA or AMD ROCm/PyTorch availability, but the correct setup depends on the GPU, OS, Python version, and PyTorch build. Do not install random GPU wheels or assume a GPU is being used just because the computer has one.

Run:

```fish
./check_ocr_gpu.fish
```

Review [`README_GPU.md`](README_GPU.md) for additional guidance. If the GPU runtime is not working, configure `MTG_OCR_GPU` to force CPU mode if supported by the current client, then verify performance and results.

## Troubleshooting

- **Server connection fails:** verify `MTG_SERVER_URL`, server reachability, Docker service status, and that the client API key matches the server's scanner API key.
- **Unauthorized API requests:** check the key carefully and confirm any required Cloudflare Access service-token configuration.
- **Camera device missing:** for a local camera, check `ls -l /dev/video*` and `v4l2-ctl --list-devices`; for optional scrcpy mode also check `lsmod | grep v4l2loopback` and `scrcpy_camera.log`.
- **Mobile page says API unavailable:** confirm the updated Flask container was rebuilt with `scanner-client/mobile-app/`, then check `/api/scanner/mobile/options` while signed in and verify Cloudflare Access protects the hostname or both the PWA path and `/api/scanner/mobile/*`.
- **Mobile title OCR is wrong:** the OCR output is only a suggestion. Correct the name manually and confirm the exact set and collector number before saving.
- **Phone stream starts but no frames arrive:** check the `scrcpy` log, camera permissions, V4L2 device number, and `v4l2loopback` compatibility with the running kernel.
- **OCR is slow:** verify which Python interpreter the launcher reports, whether the correct dependencies are installed in that environment, and whether GPU acceleration is actually available.
- **Poor card recognition:** improve focus and avoid glare if possible; keep the card flat and fully inside the camera view. Review the result before saving it.
- **Missing Python module:** activate the intended virtual environment and run `python -m pip install -r scanner_requirements.txt` using that environment's Python.

## Safety and data handling

- The scanner sends requests to the configured server. Only point it at a server you control or are authorized to use.
- Treat the desktop scanner API key and any Cloudflare Access service-token credentials as secrets. Never place them in the PWA, browser storage, or a shared APK.
- When server validation rejects a scan that was already queued while offline, the payload is preserved in `scan_queue_rejected.jsonl` for review rather than retrying forever or blocking later queued scans.
- Verify recognized card, set, finish, owner, and quantity before accepting a scan or batch operation.
- Back up the server's inventory database before testing new builds or doing large imports.
- Avoid posting logs/configuration publicly if they contain credentials, private server addresses, or personal data.

## Relationship to the main project

The main Flask server and Docker setup are in the repository root. The server owns the inventory database, accounts, price history, deck data, and web interface. The client is a separate application that sends scan-related requests to the server's dedicated API.

For server setup, deployment, security, database backups, and web features, see the repository's top-level `README.md`.

### Account, location, and vending behavior

The desktop scan confirmation includes an account-aware person selector, an independent storage-location selector, and a **Mark for vending** checkbox. It loads people and locations from the session-authorized `/api/scanner/mobile/options` endpoint. Vending is not inferred from the storage location, including `free`.

The updated server validates person/account mappings, persists physical location separately from vending status, and stores scans under the canonical active person. Non-admin mobile sessions can scan only into their linked person’s collection. Client-side controls are not a security boundary. Read `SERVER_INTEGRATION.md` before deploying these features to your friends.

## Version notes

**v39 full-repository update:** Adds account-aware person options, location and vending fields, stable scan IDs for retry safety, and an Android-friendly installable PWA at `/scanner/mobile/`. The main Flask server supplies the PWA and routes, validates session-scoped person access and CSRF, and persists vending independently from location. The PWA does not contain shared API keys or Cloudflare service-token secrets.

**v39.1 mobile scanner update:** Adds controllable hardware zoom where supported and a digital-crop fallback, continuous capture that keeps the camera active between cards, automatic OCR-assisted printing search in continuous mode, and desktop-style queries that support optional collector numbers and set codes.

This is an unofficial community project and is not affiliated with or endorsed by Wizards of the Coast. Magic: The Gathering is a trademark of Wizards of the Coast LLC.


### Mobile scanner v39.2

Mobile printing discovery uses the server local `data/mtg_art_hashes.db` catalog and local TCGCSV price snapshot; it does not query the Scryfall search API. Candidate card thumbnails are still loaded from Scryfall image CDN URLs. Ensure the local art/catalog DB is installed and current on the server.


### Mobile scanner v39.3

Title OCR now detects the card boundary first and crops the title bar relative to the card, rather than assuming the card fills the viewport. Low-confidence recognition tries a binarized alternate crop; if card-boundary detection fails, it samples several vertically distributed strips. The page reports OCR confidence and detection score to support local camera tuning.


### Mobile batch-scanning workflow (v39.8)

When a printing is selected, the mobile scanner shows a fixed **Save & next** action above the Android navigation area. It stays available while you scroll to review results or inventory options. After a successful save in continuous mode, the page clears the selected printing, keeps the camera running, and scrolls the capture preview back into view. Person, location, and finish choices are retained for batch work; quantity returns to 1 and the vending checkbox resets after each save.


### Batch scanning vending mode (v39.8.1)

The vending checkbox is a session/batch setting and is preserved after each successful card save. The fixed mobile save dock contains a matching “Mark all cards in this batch for vending” checkbox, so the mode can be changed without scrolling. Turn it off for cards being allocated to decks; turn it on for a bulk/pulled-card batch intended for vending. Quantity still resets to 1 after each successful save. The setting is not persisted across a browser reload, to avoid accidentally carrying a vending batch into a later deck-scanning session.


### Mobile v39.9 — diagonal card handling

The mobile OCR estimates in-plane card skew from a small, downscaled edge-orientation histogram. When a diagonal card is detected, it rotates the image onto an expanded canvas before card-boundary detection and OCR. The correction is accepted only when the card-boundary score supports it; straight cards keep the existing fast path. The prediction banner reports the applied correction angle for local tuning.


### Mobile scanner v39.11: OCR sanity check

Footer set/collector OCR is corroborated against an independently read title before quick-confirm is offered. A conflicting footer is ignored; unreadable titles keep candidate confirmation manual. See `../docs/CHANGELOG.md`.
