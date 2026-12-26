# MFA encryption and key management

CardScanner stores MFA credentials using the current format only.

## Stored values

- **Authenticator secret:** a Fernet token prefixed with `mfa2:`. The encryption key is derived with HKDF-SHA256 and the fixed `secret` purpose.
- **Recovery codes:** only HMAC-SHA256 verifiers are stored. Their key is independently derived with HKDF-SHA256 and the fixed `recovery` purpose. Each generated recovery code can be used once.

The two purposes are cryptographically separated. New enrollments and replacement recovery-code sets are written using these formats, and the application accepts no alternate storage format.

## Deployment key

`MFA_ENCRYPTION_KEY` is preferred. When it is not configured, CardScanner uses `SESSION_SECRET`. These are deployment-generated high-entropy application secrets, not user passwords.

Keep the exact active MFA key material in protected configuration backup, separately from database backups. A restored database containing MFA-enabled accounts must use the same key material that encrypted those records. Changing or losing the key prevents the application from decrypting authenticator secrets. In that situation an administrator must reset MFA for the affected accounts so they can enroll again.

## Restore requirements

Production's active `users.mfa_secret` and `users.mfa_recovery` values were confirmed migrated to the current format on 2026-12-26.

A database restore must contain the current MFA formats. A pre-migration backup is not a supported MFA restore source: authenticator secrets in that backup will not decrypt and recovery-code verifiers will not validate. The application fails closed at the MFA step; it does not bypass two-step login. Before putting such a database back into service, an administrator must explicitly reset MFA for the affected accounts and have users enroll again where MFA is required.

For PostgreSQL, apply the normal ordered schema migrations before serving traffic. Migration `0021_mfa_v2_only.sql` removes the obsolete recovery-format marker column. SQLite startup removes that column from existing databases when the linked SQLite version supports `ALTER TABLE ... DROP COLUMN`; new SQLite databases do not create it.

Never include live deployment secrets or recovery-code plaintext in issue reports, logs, or database exports.
