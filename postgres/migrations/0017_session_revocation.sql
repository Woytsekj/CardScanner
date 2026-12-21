-- Per-account session version. Every signed-in session records the version it
-- was issued with; raising the number signs the account out everywhere
-- (password change or reset, deactivation, role change, MFA changes, or
-- "sign out of all devices"). Existing accounts start at 1.
ALTER TABLE app.users
    ADD COLUMN session_version BIGINT NOT NULL DEFAULT 1;

COMMENT ON COLUMN app.users.session_version IS
    'Incremented to revoke every existing session for the account.';
