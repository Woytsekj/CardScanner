-- Remove the recovery-format marker now that every supported account uses the current MFA format.
ALTER TABLE app.users
    DROP COLUMN IF EXISTS mfa_recovery_version;
