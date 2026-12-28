# CardScanner changelog archive

This file consolidates the historical root-level change notes that previously lived in separate `CHANGES_*.md` files. Entries are preserved below under their original filenames.


---

## Notification center (#66)

- New **in-app notification center** (bell with unread count, `/notifications`): view, mark as read, dismiss, filter by type. PostgreSQL mode only; the default SQLite mode says so instead of pretending.
- Per-user **preferences** for each event type and each channel (in-app now; e-mail and webhook choices are stored for when those channels exist). Price increases and decreases are separate event types. Account-security notices cannot be turned off.
- Features emit typed events through one service (`emit_notification` / `notifications.py`) and never talk to Discord or e-mail directly. Collection events are only delivered to the account itself, its managing admin or a superadmin. Repeated events with one key are grouped.
- Superadmins can send a **server-wide announcement**, labelled "Server announcements" and recorded in the audit log (the message text is not).
- `NOTIFICATION_RETENTION_DAYS` (default 90) cleans up read, dismissed and expired entries. See [`NOTIFICATIONS.md`](NOTIFICATIONS.md).
- Not in this change: queued delivery and retries (#111), Discord/Fluxer (#31), e-mail (#110), and the price-alert rules and thresholds.

---

## Backup encryption, retention and restore verification (#81)

- Optional **encryption at rest** of PostgreSQL dumps and the application-data archive using `age` public keys: the backup host holds only public keys, the private key stays offline. `BACKUP_REQUIRE_ENCRYPTION=1` refuses plaintext backups. The readable dump is staged on local storage, never on the backup share. Key helper: `python3 -m postgres.backup_keys generate`.
- Application data (deck covers) is now backed up and restorable (safe extraction, no links or traversal); configuration and secrets are deliberately excluded and documented.
- Retention by count and by age (`BACKUP_RETENTION_DAYS`), applied to whole sets and never to the newest; optional offsite copy (`BACKUP_OFFSITE_DIR`).
- Restore verification now decrypts with an offline key, compares the dump's contents list, row counts and migration version with the backup record, and can run against a throwaway, network-isolated PostgreSQL (`postgres/docker-compose.restore-test.yml`).
- Error output is scrubbed of DSN passwords and key material; new backup folders are `0700`, files `0600`, and an open existing folder is reported.
- See [`POSTGRES_BACKUPS.md`](../postgres/docs/POSTGRES_BACKUPS.md). Existing unencrypted backups remain valid.

---

## Security audit log (#80)

- New append-only, hash-chained audit log: sign-ins and failures, throttling, logout and session revocation, password changes and resets, two-step login changes (including recovery-code use), account create/delete/activate/deactivate/rename, role, manager and collection assignment changes, and collection visibility. Superadmins read it at `/admin/audit` and can verify the chain.
- No credentials, codes, tokens or hashes are ever stored; unknown usernames are stored only as a keyed fingerprint; user-controlled text is normalised so it cannot forge entries.
- Retention (`AUDIT_RETENTION_DAYS`, default 365) and failure behaviour (`AUDIT_FAILURE_MODE`, default closed) are configurable. Migration `0018_audit_log.sql`; SQLite creates the table on start.
- See [`AUDIT_LOGGING.md`](AUDIT_LOGGING.md).

---

## CI security automation (#79)

- Trivy now **fails** the build on fixable HIGH/CRITICAL findings (it was report-only). New `pip-audit` workflow (pull requests, `main`, weekly). Dependabot for Python, both Dockerfiles and GitHub Actions.
- Time-limited, owner-attributed exceptions in `.github/security-exceptions.json`; expired entries fail CI.
- All GitHub Actions pinned to commit SHAs; the AppImage release step moved to its own job so the build job is read-only.
- Bumped `cryptography` to 50.x: the 47.x image had three fixable HIGH advisories that the new gate caught immediately.
- See [`SECURITY_SCANNING.md`](SECURITY_SCANNING.md).

---

## Reverse-proxy and origin hardening (#78)

- `X-Forwarded-For` / `X-Forwarded-Proto` are now believed only when the direct peer is listed in the new `TRUSTED_PROXIES` setting (default: loopback and private ranges). Other clients can no longer spoof their address or claim HTTPS; forwarded headers from them are discarded.
- `X-Forwarded-Host`, `-Port`, `-Prefix`, `Forwarded` and `X-Real-IP` are never trusted.
- New [`docs/DEPLOYMENT_SECURITY.md`](DEPLOYMENT_SECURITY.md): request path, binding and firewall guidance with placeholder addresses, Cloudflare Tunnel vs Access, and a manual verification checklist.
- `docker-compose.yml` / `.env.example` now warn that `WEB_BIND_ADDRESS=0.0.0.0` is only safe behind a firewall. No change to the default bind, so existing installs behave as before.

---

## Authentication and session hardening (#77)

- Changing your own password now requires the current password; wrong attempts count toward the login lockout.
- Per-account session version: password changes/resets, deactivation, role changes and two-step login changes sign the account out of every other device immediately. **Preferences → Sign out of all devices** added. Your own browser stays signed in after you change your own credentials.
- Absolute session lifetime (from the password sign-in, not extended by activity or MFA checks) plus an idle limit; shorter limits for administrators. See README for the settings.
- Failed sign-ins are also limited per username across all addresses (`LOGIN_ACCOUNT_MAX_ATTEMPTS`).
- Adds `users.session_version` (SQLite on start; PostgreSQL migration `0017_session_revocation.sql`).
- Not included: notifying the account owner of a password change (there is no email or notification channel yet; see #66).

---

## MFA v2-only enforcement (#119)

- MFA storage and verification now accept only the current purpose-separated HKDF-SHA256 format: `mfa2:`-prefixed encrypted authenticator secrets and HKDF-derived recovery-code verifiers. Legacy derivation, decrypt fallback, recovery fallback, and startup conversion paths have been removed.
- PostgreSQL migration `0021_mfa_v2_only.sql` removes the retired recovery-format marker; SQLite startup removes it from existing databases when supported.
- **Restore impact:** pre-v2 database backups are not supported as direct MFA restores. The application fails closed rather than bypassing MFA. Before returning such a restore to service, reset MFA for the affected accounts and require re-enrollment where policy requires it. See [MFA encryption and recovery](MFA_ENCRYPTION.md).

---

## Two-step login (#58)

- Accounts can add a second sign-in step: a 6-digit code from an authenticator app, with 10 single-use recovery codes. Secrets are stored encrypted; codes cannot be replayed; wrong codes share the existing login lockout.
- `MFA_REQUIRED` (`admins` by default, `all`, or `off`) controls who must set it up. Administrators are walked through setup at their next sign-in unless it is set to `off`.
- New Preferences panel to turn it on or off and renew recovery codes; Admin can reset another account's two-step login.
- The desktop scanner asks for the code after the password.
- New columns on `users` (SQLite adds them on start; PostgreSQL migration `0016_two_step_login.sql`). New dependencies: `cryptography`, `segno`.

---

## CHANGES_deck-allocation-foil-fuzzy_v39.12.2.md

# CardScanner v39.12.2 — Fuzzy printing assignment and generic basic lands

## Fuzzy assignment uses the selected physical printing

- When fuzzy mode finds a same-Oracle card with a different printing and the user assigns/moves that inventory copy into the deck, the selected deck requirement is updated to the actual inventory printing. Generic basic-land requirements also update to the selected actual printing when assigned, even with fuzzy mode off.
- The deck requirement's Scryfall ID, set, collector number, finish, and TCGplayer mapping are updated from the chosen copy where available. The deck's card image therefore follows the physical printing the user selected.
- Generic basic-land requirements update their displayed art to the first/most recently selected physical printing when fuzzy mode is used, while their `Any artwork / printing` flag remains enabled.
- The inventory row remains the physical source of truth; its owner, quantity, finish, set/collector data, and storage location are preserved by the existing move behavior.

## Generic basic lands

- Plains, Island, Swamp, Mountain, Forest, Wastes, and the five Snow-Covered basics are automatically marked as `Any artwork / printing` when decks are imported or cards are manually added.
- Existing deck entries for those basic land names are marked generic by a one-time, idempotent migration.
- A generic land requirement matches the same land name across different Scryfall printings/art without needing global fuzzy mode, while always respecting normal versus foil finish.
- Inventory source rows still show each actual owned printing and its location, so the user can choose the physical copies to assign. The requirement continues to match all art variants of that same named basic land after its displayed image changes.
- The Edit card dialog exposes the `Match any artwork/printing` option, allowing a generic requirement to be made printing-specific, or another requirement to be made generic.

## Data safety

- Fuzzy matching changes art/printing identity only; foil and nonfoil remain distinct so finish-specific pricing stays accurate.
- Adds `deck_cards.any_printing` with a default of `0`; existing non-basic entries are unchanged.
- Does not alter inventory ownership, quantities, prices, price history, physical locations, or card scanning data.
- No database reset is required.


---

## CHANGES_deck-allocation-foil-fuzzy_v39.12.md

# CardScanner v39.12 — Deck allocation, finish-aware imports, and fuzzy matching

This patch is built against the exact source snapshot uploaded from the current `main` working tree. It is not based on the older Blueprint/routes layout.

## Deck ownership and allocation

- A one-time database migration creates/reactivates the existing person `Jonathan` and assigns every existing deck to that person. A corrective migration also retires the mistaken `People Jonathan` alias when no inventory rows use it. It does not modify `inventory.owner`, inventory quantities, locations, deck assignments, or price history.
- Deck settings are moved near the deck header and the owner field is required to select one active person.
- The deck owner is authoritative for inventory comparison; the old separate comparison-owner selector is removed.
- Deck requirements show every matching inventory source in priority order: green (already in this deck), yellow (owner's free pool), blue (owner's other deck), purple (another person's copy), and red (no matching copy exists in tracked inventory).
- Source details include quantity, owner, associated deck/free pool, storage location, finish, set, and collector number.
- Blue and purple copies are included before the red buy count. Jonathan's blue copies count as owned for value totals; purple copies do not become Jonathan-owned.
- Moving a blue copy prompts for confirmation. The endpoint verifies the card is actually required by the destination deck and belongs to that deck's owner. A full-quantity move changes the allocation; a partial move splits the inventory row. Owner, finish, printing, and physical location are preserved. The previous deck's `deck_cards` requirement is not deleted, so that deck now shows the moved copy as blue.
- Purple cards cannot be moved automatically and never have their ownership changed by this flow.

## Imports and pricing

- ManaBox/collection CSV imports now honor an explicit `Foil` flag before a generic `Finish` field, including explicit `true` and `false` values.
- Archidekt, Moxfield, and deck CSV finish parsing honor explicit boolean/string foil values. Archidekt modifier lists can also identify foil.
- Import merge keys include printing and finish so normal and foil copies, or distinct printings, are not collapsed together.
- Deck price summaries continue to show all prices that are available and label the result as partial when other copies lack metadata/prices. A priced `$0.00` entry is still recognized as priced data.
- Fuzzy matching compares Oracle IDs when both sides have them. If either side lacks Oracle metadata, it falls back to normalized card-name matching, which addresses missing metadata such as the Psychosis Crawler case.

## Data safety

No database file is included. No database reset is performed. Pre-existing inventory rows with an incorrectly stored finish are not automatically rewritten; the importer fix applies to new imports and avoids guessing the physical finish of already stored cards.

## Verification

- `python -m py_compile app.py tests/test_deck_redesign.py tests/test_deck_pricing.py` passed in the build environment.
- Jinja parsing of `templates/deck_view.html` passed.
- Isolated tests passed for Archidekt/Moxfield/deck CSV finish parsing, ManaBox foil-flag logic, fuzzy name fallback, and partial pricing (including `$0.00`).
- SQLite logic checks passed for source ordering, stock accounting, and a moved copy appearing blue in its previous deck.
- The full Flask route/database test suite was not run in the build environment because Flask is not installed there. The added `tests/test_deck_redesign.py` includes route/migration coverage to run in the project's normal virtual environment.


---

## CHANGES_inventory_overhaul.md

# Inventory, deck, and vending update

## What changed

- Physical storage (`inventory.location`), deck membership (`inventory.deck_id`), and vending eligibility (`inventory.for_vending`) are separate fields.
- The one-time database migration marks legacy cards in `Free` for vending when `for_vending` is first introduced. Cards already assigned to a deck are not marked for vending. This is a one-time compatibility backfill: newly scanned, manually added, or imported cards in `Free` are not automatically put up for sale; explicitly mark them for vending. The migration does not re-enable a card that an administrator later opts out of vending.
- Legacy records whose old location text exactly matches a saved deck name are linked to that deck once. After the migration, changing physical storage to a string that happens to match a deck does not assign a card to that deck.
- Assigning a card to a deck clears its vending flag. Unassigning it does not silently opt it back into vending; an administrator can choose this with the individual toggle or bulk editor.
- Vending pages, CSV export, and labels use the vending flag instead of requiring the physical location to be `Free`.
- The inventory page has bulk selection and bulk editing for vending eligibility, storage location, and deck assignment. Filter by owner first (or use `owner:Name`), then select all currently matching rows.
- Search supports a local subset of Scryfall syntax: `set:`, `cn:`, `name:`, `t:`, `o:`, `c:`, `r:`, `is:foil`, `owner:`, `loc:`, `deck:`, `vending:`, `order:` and `direction:`. Metadata-based searches only match cards whose Scryfall metadata has been enriched.
- `order:set direction:asc` sorts by set and then by numeric collector number, where possible.
- Standard inventory CSV export/import now preserves the vending flag when that column is present.
- Automated regression tests cover legacy migration, one-time backfill, bulk vending operations across physical locations, deck assignment isolation, deck comparison, and Scryfall-style filtering/sorting.

## Suggested deployment

1. Back up the inventory database.
2. Merge the feature branch only after the required `docker-test` job passes.
3. Pull the merged `main` on the server and rebuild the web container: `docker compose -p mtg_scanner up -d --build web` (include `updater` if the updater image or its dependencies changed).
4. Open the inventory page and verify that legacy `Free` cards are marked for vending, then use the owner filter or `owner:FriendName` query to find a friend's cards, select all matching rows, choose **Mark for vending**, and apply.
5. Inspect several deck-assigned cards and confirm that assigning them to a deck removes them from vending while keeping their storage location unchanged.


---

## CHANGES_scanner-mobile_v39.11.md

# CardScanner Mobile v39.11 — title-corroborated metadata

## Why
A single OCR read of the collector footer could produce a valid-looking set/number pair for a different card. The client then treated one local result as definitive and displayed the one-tap confirmation without reading the title.

## Changes
- Footer metadata is now an early clue, not a sufficient standalone reason to auto-confirm a card.
- The mobile client always reads the title before accepting a unique footer candidate. A strong title disagreement discards the OCR set/collector pair and searches the local catalog by title instead.
- If the title OCR is too weak to corroborate or reject footer metadata, the scanner may display local footer candidates for manual selection, but it suppresses the one-tap Yes confirmation.
- Local EasyOCR fallback now reads both footer and title even when the footer query returns one result. It returns metadata as verified only when the independently recognized title agrees with that catalog card.
- The local search endpoint no longer falls back to a footer-only result when a non-empty title query conflicts; footer-only recovery remains available when the client explicitly has no usable title.
- Added regression coverage for a wrong unique footer match (e.g. `FRA #367` returning a different card than the visible title).
- Bumped the PWA service-worker cache so Android browsers fetch the updated scanner JavaScript.

## Performance / behavior
The browser reuses its existing OCR worker and does one title crop after the footer pass. This adds one lightweight title check to unique-footer scans, intentionally trading a small amount of latency for protection against confidently wrong card selection. There are still no live Scryfall search calls.


---

## CHANGES_scanner-mobile_v39.5.md

# CardScanner Mobile v39.5 — desktop-style local OCR

This follow-up is intended for local development first. It keeps card-printing and price lookup local and makes the mobile recognizer use the same OCR family and local fuzzy-name matching strategy as the desktop scanner.

## Changes

- Adds authenticated `POST /api/scanner/mobile/recognize`, accepting a cropped card image and running EasyOCR locally on the CardScanner server.
- Uses original, contrast-normalized grayscale, and Otsu title crops; ranks OCR text against distinct names from the local `mtg_art_hashes.db` catalog using WRatio, following desktop scanner behavior.
- Reads the card footer with EasyOCR too. When local set code and collector number identify a printing, the API returns that name as a suggestion; saving still requires user confirmation.
- Adds fuzzy local catalog correction for common OCR misspellings when SQL contains-search returns no result.
- Allows exact set-code plus collector-number local lookup without requiring a readable title, so footer metadata can rescue a badly read title.
- The endpoint makes no Scryfall API calls. The first local EasyOCR use may need to download EasyOCR model weights if they are not already cached; subsequent recognition runs locally.
- Browser Tesseract remains a fallback if the local OCR endpoint is unavailable.

## Testing

Added tests for fuzzy local correction, set/collector recovery when title OCR is unusable, the EasyOCR endpoint, and the mobile page integration. Run the full Flask test suite and test multiple real cards on the local development instance before deploying.


---

## CHANGES_scanner-mobile_v39.9.md

# CardScanner Mobile v39.9 — diagonal card handling

## Changes
- Estimates diagonal card rotation from downscaled edge directions before OCR.
- Tries an expanded, non-clipping rotated canvas only when a clear skew peak is present.
- Compares the rotated card-boundary score with the original detector and accepts the correction only when the result is at least as plausible.
- Runs existing footer-first, title, and local catalog recognition on the deskewed image, increasing the chance of reading cards that land diagonally.
- Reports the correction angle in the prediction banner for debugging.
- Bumps the PWA service-worker cache and application version.

## Limitations
- Corrects in-plane rotation (a card turned clockwise/counter-clockwise). It does not perform full perspective/keystone rectification for a card viewed at a steep angle.
- Image art and a patterned background can create ambiguous edge directions; the correction is accepted only if card-boundary detection improves. Manual printing confirmation remains required.

## Validation
- Python syntax compilation and mobile JavaScript syntax checks passed.
- The orientation estimator was checked against upright and synthetically rotated card imagery; on-device accuracy and latency still need testing with the user's scanner chute.


---

## CHANGES_scanner_integration_v39.md

# CardScanner v39 integration notes

This update combines the v39 scanner-client changes with the main Flask endpoints required to use the client and Android PWA.

## Main Flask application

- Added account-session scanner options, pricing, and scan-write APIs shared by the desktop and mobile scanner clients. Scanner requests inherit the signed-in account's collection permissions.
- Extended authenticated scan writes to validate optional `person_id` / `account_id`, carry storage location independently, and persist the separate `for_vending` field from `is_vending` / `vending` aliases.
- Scan deduplication now accounts for location and vending status, so copies in separate physical/vending buckets do not merge. Stable `scan_id` requests are idempotent.
- Added a same-origin installable PWA at `/scanner/mobile/` and session-authenticated APIs for scanner options, price lookup, and scan saves.
- Injects a session-specific CSRF token into the served PWA HTML, disables caching of authenticated HTML/API data, and scopes camera permission plus required Tesseract/Scryfall CSP allowances to the mobile page.
- Mobile scan endpoints authorize the selected person server-side. Non-admin accounts are restricted to their single `users.person_id` mapping; admin accounts may choose any active person. Vendor-only accounts cannot access the scanner.

## Client

- The PySide6 desktop scanner keeps its existing card detection interface, adds location/vending controls, account-aware person choices, stable scan IDs, and improved validation/rejected-queue handling.
- Added an Android-friendly PWA using the phone's built-in camera, OCR name suggestion, and exact Scryfall printing selection. It does not embed a scanner key or Cloudflare service-token secret.
- The Fish launcher defaults to the desktop camera. The old scrcpy phone-as-PC-camera workflow remains optional.

## Schema and deployment notes

- The existing database schema already contains `inventory.location`, `inventory.deck_id`, and `inventory.for_vending`; no new inventory schema is required by these scanner routes.
- Physical locations remain free-form text labels because the app has no dedicated location table. Mobile location options are collected from existing inventory labels plus `Free`; both desktop and mobile clients also permit a new free-form location label.
- The current account model associates at most one default person with each login account. This release enforces that model rather than adding a many-to-many mapping implicitly.
- Prefer Cloudflare Access protection for the full public hostname. With path-scoped applications, explicitly cover `/scanner/mobile`, `/scanner/mobile/*`, and `/api/scanner/mobile/*`; each friend still requires a CardScanner login mapped to an active person.

## Validation and remaining checks

- Python syntax compilation and JavaScript syntax checks passed.
- All six scanner-client regression tests passed.
- The Flask route suite could not be executed in the artifact runtime because Flask was absent and package-index access was unavailable. New route regression tests were added in `tests/test_scanner_mobile_api.py`; run the repository's `python -m unittest discover -s tests -t . -p 'test_*.py' -v` command in its normal dependency/container environment.
- The desktop GUI camera and Android install/camera flow still need device testing. Cloudflare Access policy behavior must be verified in the actual deployment.


---

## CHANGES_ui_login_theme_v39.12.4.md

# CardScanner v39.12.4 — Theme selector placement

- Removed the theme selector script from the login page.
- Removed the theme.js fallback that injected the selector into `.auth-card`; theme selection is now only injected into authenticated application pages with a top navigation bar.
- Kept saved theme preferences and all existing themes unchanged after sign-in.
- Bumped static asset cache-busting query versions to v39.12.4.


---

## CHANGES_ui_regression_fixes_v39.12.5.md

# CardScanner v39.12.5 — UI regression fixes

- Decks created by older/manual paths with a NULL owner now receive the signed-in account's linked Person when available; otherwise Jonathan is preferred, followed by the first active Person.
- The deck header, owner summary, and owner selector all display the effective deck owner consistently.
- The mobile PWA retains its own scanner release label (`v39.11`) instead of inheriting the web application's version number. This keeps the scanner client release independent from web UI hotfix releases.

No inventory ownership, card quantities, storage locations, price history, or scanner client behavior is changed.


---

## CHANGES_ui_themes_grid_vending_v39.12.3.md

# CardScanner v39.12.3 — UI themes, grid-first inventory and vending price history

## Changes
- Inventory now opens in Grid mode by default; users can still switch to List.
- Grid price cells flow as Scanned / Normal on the first row and Row / Foil on the second row. Normal and Foil use distinct accent treatments for quick comparison.
- Inventory pagination appears both above and below the results so mobile users can move pages without returning to the top.
- Added browser-local theme selection across Inventory, Vending, Decks, Deck View, Admin and Login: Dark, Midnight Blue, Forest and Light. The selected theme persists in that browser and does not affect other users.
- Vending cards with a TCGplayer ID now have a Price History dialog with 3-day through 1-year ranges, saved price stats and chart.
- Authorized vendor accounts may use the price-history API only for cards explicitly marked for vending; admins retain access for the full inventory.
- Cards without a TCGplayer product ID show why history cannot be opened.

## Data and safety
- No database schema change or data migration is required.
- No inventory, pricing, quantity, owner, deck or finish records are modified by this UI release.
- No database files, runtime data, backup files or production credentials are included. The existing scanner example configuration is included with blank values and obvious placeholders only.


---

## CHANGES_v36.md

# v36 changes (from v35)

Performance
- `get_tcg_prices()` caches the parsed price snapshot and reloads only when the file changes.
- `ensure_people_and_auth()` runs once per process; `current_user()` is resolved once per request.
- `/` no longer re-runs `migrate_db()` and no longer queries the full inventory twice when unfiltered.

Correctness
- `/api/scan` accepts an optional `scan_id`; a retried scan with the same id is acknowledged
  (`"duplicate": true`) without incrementing quantity. Old scanners that omit it behave as before.
- `/update` validates the row id and returns 404 for missing rows.
- CSV import skips rows whose owner is not an active person and reports them (`unknown_owners`).

Hardening
- API errors no longer include internal exception text.
- Removed unused Cloudflare Turnstile allowances from the CSP.
- `/vending` and `/vending/export.csv` have explicit auth decorators.
- Optional non-root containers via `APP_UID` / `APP_GID` (default unchanged).

Access is unchanged: LAN `http://SERVER-IP:5000` and the Cloudflare tunnel both work.


## Nightly database backups

- Added a dedicated backup container that creates a consistent SQLite backup every night.
- Backs up both `mtg_inventory.db` and `mtg_art_hashes.db`.
- Archives are written to `data/backups/` and the newest two are retained.
- Default schedule is 2:00 AM `America/New_York`; all settings are configurable in `.env`.
- SQLite's backup API is used so WAL-mode changes are captured safely.

---

## scanner-client/CHANGES_scanner-client_v39.md

# CardScanner v39 — scanner integration change summary

## Desktop scanner

- Added a storage-location selector and an independent **Mark for vending** checkbox.
- Person options now retain the server's person ID and current linked-account username; the UI shows the mapped account when available.
- Scanner requests include `person_id`, `account_id`, `location`, `location_id`, `storage_location`, vending metadata, and a stable scan ID for safe retries.
- Added matching desktop options route and server validation/persistence in the main Flask application. Physical location, deck assignment, and vending status remain independent.
- Local fallback inventory tracks account/person, location, and vending separately.
- 4xx validation/authorization failures are shown as rejected scans rather than being treated as offline saves. Later queue rejections are preserved in `scan_queue_rejected.jsonl` and do not block later queued scans.
- The Fish launcher defaults to the local desktop camera instead of automatically starting `scrcpy`; set `MTG_SCRCPY_CAMERA=1` to opt into the legacy phone-as-PC-camera workflow.

## Android PWA

- Added `mobile-app/`, an installable same-origin PWA at `/scanner/mobile/`.
- Uses the phone camera directly, with Tesseract.js title OCR as a suggestion, manual name correction, Scryfall printing selection, finish/quantity, person, location, and vending options.
- Uses the CardScanner login session plus CSRF validation; does not ship the scanner API key or a Cloudflare service-token secret to the browser.
- The PWA caches only static assets; authenticated HTML containing a CSRF token and all API/inventory responses are not cached.
- The mobile routes are implemented in `app.py`, including person authorization, price lookup, and safe scan writes.

## Important account-model limitation

The current main app's schema maps each web login to at most one default person through `users.person_id`. This release scopes non-admin mobile access to that person. Supporting multiple people under a single login will require a deliberate one-to-many account/people schema migration and admin UI change; it is not inferred from the current schema.

## Validation

- Python syntax compilation passed for the edited Flask app, scanner modules, and tests.
- The environment used for this artifact did not have Flask installed and could not access PyPI, so the Flask route/test suite could not be executed here. The new regression tests are included under `tests/test_scanner_mobile_api.py` and should run in the repository's normal CI/container environment.
- Desktop GUI camera flow and Android camera/PWA install still require device-level testing. No live Cloudflare deployment was available to verify Access policy configuration end-to-end.


## Production data synchronization

- Added scanner-key-authenticated server endpoints for a small client-data manifest and allow-listed downloads of `mtg_art_hashes.db` and `tcg_prices.json`.
- Art-catalog downloads use a consistent SQLite backup snapshot, including committed WAL data. The server reports source modification time, printing count, non-empty image-hash count, byte size, and SHA256.
- Desktop sync compares hashes and downloads only changed files. It stages files beside the local copy, validates SHA256 plus SQLite integrity/schema or TCGCSV JSON structure, then atomically replaces the local file.
- Added automatic synchronization at startup (configurable with `MTG_SCANNER_SYNC_ON_STARTUP`) and a **Sync Server Data** button for manual refresh.
- Failed or incomplete downloads leave the last valid local data intact. The scanner continues to use its local copies when the production server is unavailable.
- The existing TCGCSV updater continues its hourly checks. This change distributes the current production art-hash database; it does not create an art-hash builder or schedule catalog regeneration. The current repository still has no automatic art-hash generation job.


---

## scanner-client/CHANGES_scanner-mobile_v39.1.md

# CardScanner Mobile v39.1

## Improvements

- Added camera zoom slider and +/- controls. Devices with a supported camera zoom use the camera track's zoom capability; others use a digital crop fallback. Captured images use the same crop the user sees in the preview.
- Added Continuous scan mode (enabled by default). Capturing a card leaves the camera active, starts OCR automatically, and searches for matching printings; after a successful save the camera remains ready for the next card. Each capture still requires the user to confirm the exact printing and explicitly save it.
- Added collector-number parsing and an optional set-code filter. Queries such as `Forest 304 C21` are translated to Scryfall `name`, `cn`, and `set` search terms. Search results show set name, set code, collector number, rarity, and reference prices for printing confirmation.
- Bumped the app-reported version to `39.1` and the PWA service-worker cache to `cardscanner-mobile-v3` so browsers refresh the static shell.

## Validation

- Inline mobile JavaScript passes `node --check`.
- Search parser spot checks passed for `Forest 304 C21`, `Sol Ring 123`, and the separate set-code filter.
- Real-device zoom support varies by Android browser/camera. A digital crop fallback is used where track zoom is unavailable.


---

## scanner-client/CHANGES_scanner-mobile_v39.10.md

# CardScanner Mobile v39.10 — one-tap unique-match confirmation

## Changes
- Adds a compact sticky confirmation bar near the top of the viewport when the local printing search returns exactly one result.
- The bar shows the card name, set code, and collector number, with a **Yes — use this card** action.
- Tapping Yes selects the unique printing and enables the existing sticky **Save & next** control. It does not save automatically, preserving an explicit inventory-write action.
- When there are zero or multiple results, the quick Yes bar remains hidden; the user can scroll to review and select the candidate list.
- The quick bar disappears after a candidate is selected or a new search begins.
- Bumps the mobile service-worker cache so the updated scanner assets reload.

## Validation
- Mobile UI regression assertions cover the quick-confirm element, unique-result condition, and select-only handler.
- Test on an Android device to verify the sticky top action remains reachable while the camera/candidate list is scrolled.


---

## scanner-client/CHANGES_scanner-mobile_v39.11.md

# CardScanner Mobile v39.11 — title-corroborated metadata

## Why
A single OCR read of the collector footer could produce a valid-looking set/number pair for a different card. The client then treated one local result as definitive and displayed the one-tap confirmation without reading the title.

## Changes
- Footer metadata is now an early clue, not a sufficient standalone reason to auto-confirm a card.
- The mobile client always reads the title before accepting a unique footer candidate. A strong title disagreement discards the OCR set/collector pair and searches the local catalog by title instead.
- If the title OCR is too weak to corroborate or reject footer metadata, the scanner may display local footer candidates for manual selection, but it suppresses the one-tap Yes confirmation.
- Local EasyOCR fallback now reads both footer and title even when the footer query returns one result. It returns metadata as verified only when the independently recognized title agrees with that catalog card.
- The local search endpoint no longer falls back to a footer-only result when a non-empty title query conflicts; footer-only recovery remains available when the client explicitly has no usable title.
- Added regression coverage for a wrong unique footer match (e.g. `FRA #367` returning a different card than the visible title).
- Bumped the PWA service-worker cache so Android browsers fetch the updated scanner JavaScript.

## Performance / behavior
The browser reuses its existing OCR worker and does one title crop after the footer pass. This adds one lightweight title check to unique-footer scans, intentionally trading a small amount of latency for protection against confidently wrong card selection. There are still no live Scryfall search calls.


---

## scanner-client/CHANGES_scanner-mobile_v39.6.md

# CardScanner Mobile v39.6 — metadata-first, faster OCR

## Recognition changes

- Read the bottom footer first, where the collector number and printed set code usually appear.
- When local catalog data resolves an exact set-code + collector-number pair to one printing, use the catalog name as the title guidance and skip title OCR.
- When metadata is incomplete or ambiguous, use the title as supporting evidence and constrain local printing search with any detected set/collector values.
- Permit a metadata-only local search only when both set code and collector number were recovered. It cannot save a scan automatically; the user must still select the printing and save it.
- Cache the local set-code vocabulary by database path/mtime/size so footer parsing doesn't scan all distinct set codes for every card.

## Speed improvements

- Reuse a single Tesseract.js worker rather than creating and tearing down an OCR worker for every crop.
- Read the footer first and skip title OCR for a unique exact metadata match.
- Reduce normal browser OCR to one footer pass and one title pass, with one alternate title crop only for low-confidence results.
- Warm the browser OCR worker when starting the camera, while the user frames a card.
- Coarsen the low-resolution card-border search grid to reduce JavaScript work on phones.
- Server-side EasyOCR fallback now reads metadata first, returns after one pass for a unique set/collector match, and otherwise uses one title pass instead of testing three title variants on every request.
- Added processing time and OCR-pass fields to the optional local EasyOCR endpoint for diagnostics.

## Set symbol note

This release prioritizes printed set-code text plus collector number. Some older/alternate cards show only a set symbol, not a text set code. True symbol-only recognition is not enabled yet; it needs a local set-symbol template/reference library and image matching. No Scryfall search is added to the scan path.

## Testing

- Added regression tests for metadata-only search and a single-pass server fast path.
- `app.py` compiles and the inline mobile JavaScript passes `node --check` in the build environment.
- The full Flask test suite could not be executed in the build environment because Flask is not installed and package downloads are unavailable; run both test suites in the local `.venv` before merging.


---

## scanner-client/CHANGES_scanner-mobile_v39.7.md

# CardScanner Mobile v39.7

- Reduced the camera view's portrait height and shrank its guide so one physical card is easier to fit on screen.
- Footer OCR now crops the lower-left collector-info rows rather than the entire bottom of the card, reducing interference from rules text, the artist credit, and copyright numbers.
- Preserves OCR row boundaries and validates that a set code is paired with a language marker and a plausible collector number before treating the footer as definitive. A noisy result such as `REN 1` is rejected rather than allowed to select a wrong printing.
- The set and collector fields returned to the UI are exposed only when a local catalog result corroborates the pair.
- Bumped the mobile static-asset cache to v10 and app version to 39.7.

Reality Fracture cards such as Screeching Soulbreaker have printed set code `FRA` and collector number `65` (often rendered `0065`). The recognition path now looks for that specific footer structure. This change does not yet perform set-symbol image matching; if a card has no printed set code, title/local-catalog guidance and manual confirmation remain the fallback.


---

## scanner-client/CHANGES_scanner-mobile_v39.8.2.md

# CardScanner Mobile v39.8.2 — compact prediction banner

## Changes
- Removed the large “CardScanner Mobile” header and subtitle to reclaim portrait screen space.
- Repurposed the green information panel as a compact scanner prediction banner: the headline shows “Scanner thinks: [card name]” after recognition, with footer/set/collector or confidence/timing details beneath.
- Errors stay visible in the same panel with a red warning style; progress and ready states stay compact.
- Metadata-first recognition only short-circuits title OCR when the local catalog returns exactly one printing. Multiple or ambiguous footer matches continue to title recognition instead of prematurely claiming a match.
- Includes v39.8.1’s sticky Save & next button and batch-persistent vending setting; quantity resets after each successful save.
- Bumped the service-worker cache name to force updated static assets to load.

## Validation
- Updated the mobile page regression assertions for the compact prediction UI and uniqueness requirement for the metadata fast path.
- Run the Python test suites and test on a real Android browser before deployment.


---

## scanner-client/CHANGES_scanner-mobile_v39.8.md

# CardScanner Mobile v39.8 — batch capture workflow

## Changes
- Added a fixed, safe-area-aware mobile save dock that appears when a printing is selected, so Save does not require scrolling to the bottom of the inventory form.
- Added a “Save & next” action for continuous mode and “Save card” when continuous mode is off.
- Reuses the existing authenticated save handler and CSRF-aware API call; no additional endpoint or browser-held credential was introduced.
- After a successful save in continuous mode, clears the selected printing and scan fields, keeps the camera active, and scrolls the capture area back into view for the next card.
- Preserves the selected person, location, and finish between scans; quantity resets to 1 and vending status resets to unchecked.
- Bumped the service-worker cache so the PWA fetches the updated client.

## Validation
- Python test assertion added for the sticky-save markup and event flow.
- JavaScript syntax and Python compilation should be rerun in the local development environment.


## v39.8.1 correction — batch vending mode

- Vending status is no longer cleared after a successful save. It remains selected for the current scan batch while quantity resets to 1.
- Added a vending toggle and explicit on/off state to the sticky dock, available during an active camera session. The main form checkbox and dock checkbox stay synchronized.
- Updated guidance to say the setting applies to every card until manually changed.
- The vending mode is session-level and resets when the page is reloaded, reducing the risk of accidentally carrying a vending setting into a later deck batch.
