# Notifications

CardScanner has an in-app notification center (roadmap #113, issue #66). It is the
foundation that e-mail, Discord and Fluxer delivery will build on; none of those
channels exist yet.

**PostgreSQL mode only.** In the default SQLite mode the bell is hidden, the
notification pages redirect to Preferences with an explanation, and the API
answers `503`. Nothing is stored.

## What users see

- A bell in the header with an unread count, refreshed every minute while the tab is visible.
- `/notifications`: the inbox (all or unread, filter by type), **Mark read**, **Mark all as read**, **Dismiss**, and the preferences table.
- Server announcements carry a "Server announcements" label so they cannot be mistaken for personal alerts.
- Repeated events that share a key are grouped into one entry with a count (`×3`) and show as new again.
- Read, dismissed and expired entries are removed after `NOTIFICATION_RETENTION_DAYS` (default 90). Unread entries are never removed by age. `0` keeps everything except expired entries.

## Event types

| Event | Meaning | Default | Can be turned off |
|---|---|---|---|
| `server_announcement` | Message from a superadmin to everyone | in-app | yes |
| `price_increase` | A card or collection row you can see went up | in-app | yes |
| `price_decrease` | A card or collection row you can see went down | in-app | yes |
| `card_sale` | A card from a collection you can see was sold | in-app | yes |
| `vending_update` | A card was added to or removed from vending | in-app | yes |
| `account_security` | Important change to your own account | in-app | **no** |

Increases and decreases are separate events so each can have its own settings. The
rules behind them (fixed and percentage thresholds, per-card versus per-row
scope, cooldowns) belong to the price-alert work that follows this foundation; this
change only provides the event types, storage and preferences.

Preferences are stored per user, per event and per channel (`in_app`, `email`,
`webhook`). Only explicit choices are stored; everything else uses the default in
`notifications.py`. E-mail and webhook choices are accepted by the data model but
the form only offers in-app today, and a forged e-mail or webhook field is ignored.

## Sending a notification from code

Features emit a typed event. They never send Discord messages or e-mail themselves.

```python
emit_notification(
    "card_sale", recipient="alice", title="Lightning Bolt sold",
    body="1 copy, $2.50", link="/vending",
    subject="alice",               # whose collection this is about
    dedupe_key="sale:12345",       # optional: groups repeats into one entry
)
```

`emit_notification` never raises. A notification problem must not break the action
that caused it. It returns the notification id, or `None` when nothing was stored
(unknown or inactive recipient, the user turned that event off, or not authorized).

For provider adapters and workers, use `notifications.notify(conn, ...)` directly with
your own connection and transaction.

## Privacy and security rules

- **Recipient scope.** Every read, mark-read and dismiss is filtered by the signed-in user. Someone else's notification id behaves exactly like a missing one.
- **Collection events** (`price_*`, `card_sale`, `vending_update`) must name the account they are about. They are delivered only to that account, the admin who manages it, or a superadmin. Anyone else is skipped at creation time.
- **Announcements** can only be sent by a superadmin, and the send is written to the audit log (recipient count only, not the message).
- **Content.** Titles and bodies are length-capped and stripped of control and bidirectional characters, and are always HTML-escaped when shown. Links must be same-site paths (a single leading `/`, no backslashes or control characters), enforced both in code and by a database constraint.
- **No secrets.** Notifications hold no credentials, webhook URLs or provider settings. Nothing here logs notification text; failures log only the exception type.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `NOTIFICATION_RETENTION_DAYS` | `90` | Days to keep read, dismissed and expired entries. `0` keeps them. |

No provider settings are needed: in-app notifications work on a local/LAN install with
no public URL and no outside accounts.

## Not built yet

- Durable queued delivery, retries and delivery status (#111).
- Per-user Discord and Fluxer webhooks, including SSRF protection (#31).
- E-mail delivery and address verification (#110) and password reset (#112).
- Price-alert rules and the code that emits `price_increase` / `price_decrease` / `card_sale` events.
- Quiet hours, digests and other frequency controls.
