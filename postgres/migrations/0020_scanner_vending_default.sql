-- Per-account default for the desktop scanner's inventory vending mark.
-- New and existing accounts default to enabled; accounts can disable it in Preferences.
ALTER TABLE app.users
    ADD COLUMN scanner_vending_default BOOLEAN NOT NULL DEFAULT TRUE;

COMMENT ON COLUMN app.users.scanner_vending_default IS
    'Whether new desktop scanner captures are marked for vending by default.';
