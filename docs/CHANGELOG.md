# CardScanner changelog archive

This file consolidates the historical root-level change notes that previously lived in separate `CHANGES_*.md` files. Entries are preserved below under their original filenames.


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

- Added `GET /api/scanner/options` for the trusted desktop scanner key, returning active people with mapped account usernames and known storage-location labels.
- Extended `/api/scan` and batch scan writes to validate optional `person_id` / `account_id`, carry storage location independently, and persist the separate `for_vending` field from `is_vending` / `vending` aliases.
- Scan deduplication now accounts for location and vending status, so copies in separate physical/vending buckets do not merge. Stable `scan_id` requests are idempotent.
- Added a same-origin installable PWA at `/scanner/mobile/` and session-authenticated APIs for mobile options, price lookup, and scan saves.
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
