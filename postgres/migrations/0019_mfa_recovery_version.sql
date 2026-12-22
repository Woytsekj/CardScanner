-- Track whether unused recovery-code hashes use the legacy key derivation
-- or the current purpose-separated HKDF-derived key.
ALTER TABLE app.users
    ADD COLUMN mfa_recovery_version SMALLINT NOT NULL DEFAULT 1;

COMMENT ON COLUMN app.users.mfa_recovery_version IS
    '1 = legacy recovery-code key derivation; 2 = current HKDF-derived key.';
