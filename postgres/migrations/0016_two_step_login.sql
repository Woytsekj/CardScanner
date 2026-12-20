-- Two-step login (TOTP). Existing accounts keep working with a password only
-- until they enroll, or until MFA_REQUIRED forces them to at their next sign-in.
ALTER TABLE app.users
    ADD COLUMN mfa_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN mfa_secret TEXT,
    ADD COLUMN mfa_recovery TEXT,
    ADD COLUMN mfa_last_counter BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN mfa_enabled_at TIMESTAMPTZ;

COMMENT ON COLUMN app.users.mfa_secret IS
    'Fernet-encrypted TOTP shared secret. Never stored in plain text.';
COMMENT ON COLUMN app.users.mfa_recovery IS
    'JSON list of HMAC-SHA256 hashes of the unused one-time recovery codes.';
COMMENT ON COLUMN app.users.mfa_last_counter IS
    'Last accepted 30-second TOTP time step; codes at or before it are rejected to stop replay.';
