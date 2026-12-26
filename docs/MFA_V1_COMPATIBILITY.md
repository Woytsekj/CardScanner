# MFA v1 compatibility and safe retirement

## Current formats and compatibility dependencies

MFA encryption material is selected by app._mfa_material():

1. MFA_ENCRYPTION_KEY, when configured.
2. Otherwise SESSION_SECRET.

These are deployment-generated application secrets, not user passwords. Keep the same material available when restoring a database that contains MFA records encrypted with it. The secrets themselves are not part of the database backup.

| Stored data | Legacy v1 representation | Current v2 representation | Compatibility path |
| --- | --- | --- | --- |
| `app.users.mfa_secret` / `users.mfa_secret` | Unprefixed Fernet token; key bytes from `_legacy_derive(material, b"secret")` | `mfa2:`-prefixed Fernet token; HKDF-SHA256 purpose `secret` | The v1 decrypt fallback is retained for old database backups/restores. Normal startup migration re-encrypts decryptable v1 TOTP secrets to v2. |
| `app.users.mfa_recovery` / `users.mfa_recovery` | JSON array of HMAC-SHA256 hex verifiers keyed with `_legacy_derive(material, b"recovery")` | JSON array of HMAC-SHA256 hex verifiers keyed with HKDF-SHA256 purpose `recovery` | The v1 verifier fallback is retained for legacy recovery hashes in old backups/restores. New/replaced recovery-code sets are v2; non-empty legacy sets cannot be bulk-rekeyed without the original one-time codes. |

`mfa_recovery_version` is the explicit version marker for recovery-code hashes (1 legacy, 2 current). TOTP ciphertext has its own version marker: the `mfa2:` prefix. There is no separate database version column for TOTP ciphertext.

## Current production status (operator-confirmed 2026-12-26)

The maintainer confirms that the live production database has already been migrated to v2 for **both** `users.mfa_secret` and `users.mfa_recovery`. Production's active rows therefore do not currently depend on v1 derivation or fallback behavior.

The remaining v1 requirement is backward compatibility for retained restore points created before that production migration. A restore from one of those older backups can reintroduce v1 records even though the current production database is fully v2. Keep the fallbacks until the oldest supported v1-containing backup and offsite/snapshot copies have expired, or a documented and tested restore procedure safely upgrades/resets every affected record.

## What migrates today

migrate_legacy_mfa_data() is called by SQLite startup in app.py and PostgreSQL worker initialization in postgres/postgres_app_startup.py.

For a legacy TOTP ciphertext, the migration:

1. Decrypts it through decrypt_secret(), which uses the v1 fallback for an unprefixed token.
2. Encrypts the plaintext with the v2 HKDF-derived Fernet key.
3. Decrypts the candidate v2 token and constant-time compares the recovered value before updating the row with a compare-and-swap guard.

This preserves existing authenticator-app enrollment during a normal supported upgrade, provided the installation retains the same MFA_ENCRYPTION_KEY / SESSION_SECRET.

Recovery-code hashes are different. The database contains only HMAC verifiers, not one-time recovery-code plaintext. Those verifiers cannot be re-keyed to v2 without the user presenting a code or replacing the recovery-code set. The startup migration only marks an empty legacy set as v2; it intentionally leaves a non-empty v1 recovery set at version 1. On successful use, the presented code is removed and unused v1 hashes remain valid. When the user replaces the recovery codes, the new set is written as v2.

## Why the v1 derivation remains

Replacing _legacy_derive() with HKDF, Argon2, scrypt, PBKDF2, HMAC, or another construction would produce different key bytes. That would make existing unprefixed Fernet tokens undecryptable and make existing recovery verifiers fail. It would be an authentication outage, not a safe cryptographic upgrade.

The legacy helper is a deliberately narrow compatibility exception:

- It is called only for the two fixed purpose strings secret and recovery.
- Its input is the installation's high-entropy deployment secret, not a user-chosen password.
- The exact v1 bytes must be reproduced to read previously stored data.
- New TOTP ciphertexts and new recovery-code sets are always written with purpose-separated HKDF-SHA256 v2 keys.
- The CodeQL suppression is attached directly to the legacy SHA-256 statement and describes the required compatibility.

Do not reuse _legacy_derive() for new formats, password storage, password-derived keys, or arbitrary application secrets.

## Backup, restore, and retirement policy

A migrated live database is not proof that all supported restores are free of v1 data. A retained restore point is still supported data and must remain readable.

### Preserve the matching deployment secret

The MFA encryption material is deliberately not stored inside CardScanner database backups. Keep the exact value that was active when the records were written in a password manager or other protected configuration backup:

- Preserve `MFA_ENCRYPTION_KEY` when configured.
- Otherwise preserve the historical `SESSION_SECRET` that `app._mfa_material()` used.
- Do not rotate or replace the active material before verifying old restored records. A different value cannot decrypt the legacy TOTP ciphertexts or reproduce v1 recovery verifier keys.
- Also preserve the private `age` backup decryption key separately when PostgreSQL backups are encrypted. The PostgreSQL backup guide explicitly excludes both application secrets and the private backup key from the archives.

### PostgreSQL backup restore

The PostgreSQL operator workflow is documented in [PostgreSQL backups and recovery](../postgres/docs/POSTGRES_BACKUPS.md). In summary:

1. Keep the original database untouched. Verify the selected backup using `python3 -m postgres.verify_postgres_backup` (or the isolated restore-test compose workflow documented there).
2. Restore the archive into a new database using `python3 -m postgres.restore_postgres_backup --target-database cardscanner_recovered --create-database` (add the documented `--backup` and `--identity-file` options as appropriate).
3. Restore the deployment configuration with the same MFA material used by the source database. Set the recovered database as the expected target in the DSN and start the application.
4. PostgreSQL worker startup calls `migrate_legacy_mfa_data()` for `app.users`. It re-encrypts decryptable TOTP ciphertexts to v2 but deliberately preserves non-empty v1 recovery verifiers.
5. Test an existing enrolled account with its authenticator app. Exercise an unused recovery code only with an agreed test account or a user-approved recovery procedure, because successful use consumes the code. Keep the source database and archive until verification is complete.

### SQLite backup restore

The SQLite backup worker creates an archive containing consistent snapshots of `mtg_inventory.db` and, when present, `mtg_art_hashes.db`, plus `backup_info.txt`. Restore to an isolated directory first; never extract over a running installation or its live files.

For a locally generated archive, an operator can make a protected recovery copy as follows (replace the archive path and directory):

```bash
ARCHIVE=/path/to/mtg_database_YYYY-MM-DD_HH-MM-SS_TZ.tar.gz
RESTORE_DIR=/srv/cardscanner-mfa-restore
install -d -m 700 "$RESTORE_DIR"
tar -tzf "$ARCHIVE"
tar -xzf "$ARCHIVE" -C "$RESTORE_DIR" --no-same-owner --no-same-permissions
find "$RESTORE_DIR" -maxdepth 1 -type f -name 'mtg_*.db' -exec chmod 600 {} +
```

The archive contains database files at its root. Inspect the archive listing first and only restore archives produced by the trusted CardScanner backup process. Keep the source archive untouched.

Start a **separate test instance** configured with both `DATA_DIR` and `DB_DIR` pointing to `RESTORE_DIR` (or set `DB_DIR` to a dedicated directory containing the restored database files). Do not mount the production database directory into that instance. Use a different published port and prevent external access while testing. Restore the original `MFA_ENCRYPTION_KEY`, or the historical `SESSION_SECRET` if that was the material used by the installation. Do not start the recovery instance with newly generated MFA key material.

SQLite application startup invokes `migrate_legacy_mfa_data()` before serving requests. Verify that an existing enrolled account can authenticate with its authenticator app. Verify recovery-code handling with an agreed test account or user-approved procedure because a successful recovery code is consumed. Inspect whether legacy rows were migrated, and confirm that unused v1 recovery hashes remain usable. Keep the original deployment and backup until verification is complete. Only after a successful rehearsal should the operator decide whether to promote the restored copy.

### Retention and offsite copies

The SQLite backup worker's `BACKUP_RETENTION` default is 2 backup archives. PostgreSQL backup sets also default to `BACKUP_RETENTION=2`; `BACKUP_RETENTION_DAYS` can retain older sets longer, and an optional offsite destination has its own configured pruning. NAS snapshots, filesystem snapshots, copies in another backup product, and operator-managed offline/offsite copies are outside CardScanner's pruning controls. The repository cannot infer when those copies expire. Operators must record and honor their own longest retention period.

A live database migration is not sufficient grounds to remove v1 support while any supported restore point may contain v1 values. Do not use the default count of two as proof that all older copies have been erased; snapshots or offsite copies may still exist. Keep the compatibility path until operators can demonstrate that every retained v1-capable restore point is expired, or a tested restore-time migration/reset procedure covers it.

### Requirements before retirement

Retirement is not approved by this change. Before removing v1 support, the maintainer must establish and test all of the following:

- Supported upgrade releases and the minimum version that automatically migrates SQLite and PostgreSQL records.
- The retention periods for local and offsite backups, including copies outside CardScanner's own retention and pruning code.
- Restore rehearsals from backups known to contain v1 TOTP ciphertext and v1 recovery hashes, using preserved application secrets.
- An explicit operator path when an old recovery set remains or the original encryption material is unavailable. MFA reset must be deliberate and never silently weaken authentication.
- Evidence that all retained supported backups have expired, or a tested restore-time migration/reset procedure that safely covers them.
- Operator instructions and release notes before the compatibility fallback is removed.

Until those checks are complete, keep `_legacy_derive()`, the unprefixed Fernet fallback, v1 recovery-code verification, and the migration tests. Track the remaining work in [Issue #119](https://github.com/Woytsekj/CardScanner/issues/119), which must remain open.
