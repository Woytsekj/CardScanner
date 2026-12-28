# Security audit log

CardScanner records sign-ins and security-sensitive account changes in an append-only, tamper-evident log that Superadmins can read at **Administration → View the security audit log** (`/admin/audit`).

## What is recorded

| Area | Events |
| --- | --- |
| Sign-in | `login_success` (with method), `login_failure` (with reason), `login_throttled`, `login_captcha_failed`, `logout`, `sessions_revoked` |
| Passwords | `password_changed` (own), `password_reset_by_admin`; failed attempts as `password_change` / `password_reset` with outcome `failure` |
| Two-step login | `mfa_enabled`, `mfa_disabled`, `mfa_reset` (by an admin), `mfa_recovery_codes_regenerated`, `mfa_recovery_code_used` |
| Accounts | `account_created`, `account_deleted`, `account_activated`, `account_deactivated`, `account_renamed` |
| Roles and assignments | `role_changed`, `account_manager_changed`, `account_person_assigned` |
| Collection security | `collection_visibility_changed` |
| Housekeeping | `audit_pruned` (retention removed old rows) |

Each entry has: UTC time, event type, outcome (`success`, `failure`, `denied`), actor, target account, client IP, a shortened user agent, and a few allow-listed details (for example the old and new role). An attempt that changed nothing (wrong current password, a request that was rejected, a manager acting outside their accounts) is recorded as a `failure` of the attempted action. Changes are detected by comparing the account's state before and after the request, so a success is only recorded when something really changed.

## What is never recorded

Passwords, password hashes, authenticator secrets, one-time or recovery codes, session cookies, CSRF tokens, authorization headers, request bodies, and collection contents. There is no field for them, and detail names that look sensitive are dropped.

- **Mistyped usernames.** People sometimes type a password into the username box. A username that does not belong to an account is stored only as `unknown:` plus a short keyed fingerprint, never as typed.
- **Forged entries.** Every user-controlled value is reduced to one bounded line: control characters, line and paragraph separators and text-direction overrides are removed, and lengths are capped. Event types and detail keys come from fixed lists.
- **Client address** uses the same trusted resolution as the login rate limits (`TRUSTED_PROXIES`, see `DEPLOYMENT_SECURITY.md`); forwarded headers from untrusted peers are ignored.
- **Application logs.** Audit details are not written to the normal application log. Only when the database write fails, one JSON line (`AUDIT-FALLBACK ...`: event, outcome, actor, target, IP) goes to the `cardscanner.audit` logger so the action is not unrecorded.

## Access

Only **Superadmins** can open `/admin/audit` or run **Verify integrity**; admins, users, vendors and anonymous visitors cannot. The page escapes everything it shows.

## Tamper evidence and append-only behaviour

- **PostgreSQL** (`app.audit_log`, migration `0018_audit_log.sql`): triggers reject `UPDATE`, `TRUNCATE`, and any `DELETE` that is not made by the retention routine.
- Every row stores an HMAC-SHA256 that covers its contents **and the previous row's HMAC**. **Verify integrity** re-walks the chain and reports the first entry whose contents changed, or where a row was removed, inserted or reordered.
- The chain key is `AUDIT_HMAC_KEY` (recommended: a separate random value) or, if unset, derived from `SESSION_SECRET`. Rows record a key id. After a key change, old rows still have their *links* checked but their signatures cannot be re-checked and are counted as "signed with an earlier key". Rotating `SESSION_SECRET` (as the README suggests after upgrades) therefore weakens verification of older rows unless `AUDIT_HMAC_KEY` is set. Keep the key out of the database host.
- **Limits.** Someone with full database or superuser access, who also knows the key, could rewrite the whole log. Tamper evidence is a speed bump for casual or partial tampering, not protection from a compromised host. Take regular off-host backups and keep the key separate.
- **SQLite** (legacy mode until #82): updates are blocked by a trigger and the chain is verified the same way, but deletes are not guarded.

## Retention

`AUDIT_RETENTION_DAYS` (default **365**). `0` keeps everything. Values from 1 to 29 are raised to 30 and negative or invalid values become 365, so a typo cannot wipe the trail. At most once an hour the app deletes rows older than the limit and records an `audit_pruned` entry (count and highest removed id). The oldest remaining row becomes the anchor for verification.

## If the audit log cannot be written

`AUDIT_FAILURE_MODE` (default **closed**):

- **closed**: a sign-in is refused (no session is created) and a sensitive change is not started or, if it already ran, the response is an error telling you the audit log is unavailable. The fallback line is written either way.
- **open**: everything continues and only the fallback line is written.

A short outage of the database therefore blocks sign-ins in closed mode, which is intentional.

## Backups

PostgreSQL: the audit table lives in the `app` schema and is included in the regular `pg_dump` backup, so restoring a backup restores the log and its chain. Restore into a database with migrations applied. SQLite: the table is in the inventory database file and is included in database backups. Because the log is append-only, a backup is the only way to recover rows removed by retention.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `AUDIT_RETENTION_DAYS` | `365` | Days to keep entries (`0` = forever, minimum 30 otherwise) |
| `AUDIT_FAILURE_MODE` | `closed` | `closed` or `open`, see above |
| `AUDIT_HMAC_KEY` | empty | Key for the tamper-evident chain; falls back to `SESSION_SECRET` |
