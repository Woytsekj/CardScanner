"""Central notification service: typed events, in-app inbox, per-user preferences (#66).

Application features emit *typed events* through ``notify`` or ``announce``.
They never talk to Discord, e-mail or any other provider. Provider delivery is
added later as separate adapters fed by a durable queue (#111, #110, #31), so
this module only knows about the in-app inbox and the preference model.

PostgreSQL only. Functions take a connection from ``connect_app_database`` and
use ``?`` placeholders. They do not commit: the caller owns the transaction.

Privacy rules enforced here:

* every query that reads or changes a notification is scoped to its recipient;
* events about someone's collection are only delivered to a recipient the
  caller's ``authorize`` callback says may see that collection;
* text is length-capped and stripped of control characters, links must be
  same-site paths, and no payload field can hold credentials or URLs of
  external destinations.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

CHANNELS = ("in_app", "email", "webhook")
# Channels that can actually deliver today. Email and webhook delivery arrive
# with #110 and #31; their preferences are stored now so choices survive.
AVAILABLE_CHANNELS = frozenset({"in_app"})

MAX_TITLE = 200
MAX_BODY = 2000
MAX_LINK = 500
MAX_DEDUPE_KEY = 200
DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100


@dataclass(frozen=True)
class EventType:
    key: str
    label: str
    category: str
    description: str
    # server  -> sent to everyone by a superadmin
    # collection -> about one account's collection; needs a subject + authorization
    # account -> about the recipient's own account
    scope: str
    default_channels: frozenset = frozenset({"in_app"})
    # Channels the user cannot switch off (security notices).
    mandatory_channels: frozenset = frozenset()


EVENTS: dict[str, EventType] = {e.key: e for e in (
    EventType(
        "server_announcement", "Server announcements", "server",
        "Messages from the server administrators to everyone.", "server",
    ),
    # Increases and decreases are separate events on purpose so each can have
    # its own preferences, thresholds and channels (see roadmap #113).
    EventType(
        "price_increase", "Price increases", "pricing",
        "A card or collection row you can see went up in value.", "collection",
    ),
    EventType(
        "price_decrease", "Price decreases", "pricing",
        "A card or collection row you can see went down in value.", "collection",
    ),
    EventType(
        "card_sale", "Card sales", "sales",
        "A card from a collection you can see was sold.", "collection",
    ),
    EventType(
        "vending_update", "Vending updates", "sales",
        "A card was added to or removed from vending.", "collection",
    ),
    EventType(
        "account_security", "Account security", "security",
        "Important changes to your own account. These cannot be turned off.",
        "account", mandatory_channels=frozenset({"in_app"}),
    ),
)}

CATEGORY_LABELS = {
    "server": "Server",
    "pricing": "Pricing",
    "sales": "Sales and vending",
    "security": "Account security",
}

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
_LINK_BAD = re.compile(r"[\x00-\x1f\x7f\\]")


class NotificationError(ValueError):
    """Raised for programmer errors: unknown event type, bad link, bad key."""


def event_type(key: str) -> EventType:
    try:
        return EVENTS[key]
    except KeyError:
        raise NotificationError(f"Unknown notification event type: {key!r}") from None


def clean_text(value, limit: int, *, multiline: bool = False) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    if not multiline:
        text = text.replace("\n", " ")
    text = _CONTROL.sub("", text)
    if multiline:
        text = "\n".join(line.rstrip() for line in text.split("\n"))
    return text.strip()[:limit]


def clean_link(link) -> str | None:
    """Return a same-site path or None. Anything else is rejected, not repaired."""
    if link is None or str(link) == "":
        return None
    text = str(link)
    if (
        not text.startswith("/")
        or text.startswith("//")
        or _LINK_BAD.search(text)
        or len(text) > MAX_LINK
    ):
        raise NotificationError("A notification link must be a same-site path starting with a single '/'.")
    return text


# ------------------------------------------------------------------ preferences
def is_enabled(conn, username: str, event_key: str, channel: str = "in_app") -> bool:
    event = event_type(event_key)
    if channel not in CHANNELS:
        raise NotificationError(f"Unknown channel: {channel!r}")
    if channel in event.mandatory_channels:
        return True
    row = conn.execute(
        "SELECT enabled FROM app.notification_preferences "
        "WHERE username = ? AND event_type = ? AND channel = ?",
        (username, event_key, channel),
    ).fetchone()
    if row is not None:
        return bool(row["enabled"])
    return channel in event.default_channels


def get_preferences(conn, username: str) -> dict[str, dict[str, bool]]:
    """Every event and channel with the user's choice applied over the default."""
    stored = {
        (r["event_type"], r["channel"]): bool(r["enabled"])
        for r in conn.execute(
            "SELECT event_type, channel, enabled FROM app.notification_preferences WHERE username = ?",
            (username,),
        ).fetchall()
    }
    result: dict[str, dict[str, bool]] = {}
    for key, event in EVENTS.items():
        result[key] = {}
        for channel in CHANNELS:
            if channel in event.mandatory_channels:
                result[key][channel] = True
            else:
                result[key][channel] = stored.get((key, channel), channel in event.default_channels)
    return result


def set_preferences(conn, username: str, choices: dict[tuple[str, str], bool]) -> int:
    """Store explicit choices. Mandatory channels are ignored. Returns rows written."""
    written = 0
    for (key, channel), enabled in choices.items():
        event = event_type(key)
        if channel not in CHANNELS:
            raise NotificationError(f"Unknown channel: {channel!r}")
        if channel in event.mandatory_channels:
            continue
        conn.execute(
            "INSERT INTO app.notification_preferences (username, event_type, channel, enabled) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT (username, event_type, channel) "
            "DO UPDATE SET enabled = EXCLUDED.enabled, updated_at = now()",
            (username, key, channel, bool(enabled)),
        )
        written += 1
    return written


# ------------------------------------------------------------------ emitting
def _recipient(conn, username: str):
    return conn.execute(
        "SELECT username FROM app.users WHERE lower(username) = lower(?) AND active",
        (str(username or ""),),
    ).fetchone()


def notify(
    conn,
    event_key: str,
    recipient: str,
    title: str,
    body: str = "",
    link: str | None = None,
    *,
    dedupe_key: str | None = None,
    subject: str | None = None,
    authorize: Callable[[str, str], bool] | None = None,
    expires_in: timedelta | None = None,
) -> int | None:
    """Create one in-app notification. Returns its id, or None when not delivered.

    ``None`` is a normal outcome: unknown or inactive recipient, the recipient
    switched this event off, or authorization refused. Programmer errors raise
    ``NotificationError``.

    Collection events must name the ``subject`` (the collection owner) and an
    ``authorize(recipient, subject)`` callback, so a notification about one
    person's cards can never reach someone who may not see them.
    """
    event = event_type(event_key)
    clean_title = clean_text(title, MAX_TITLE)
    if not clean_title:
        raise NotificationError("A notification needs a title.")
    clean_body = clean_text(body, MAX_BODY, multiline=True)
    safe_link = clean_link(link)
    if dedupe_key is not None and (not str(dedupe_key) or len(str(dedupe_key)) > MAX_DEDUPE_KEY):
        raise NotificationError("dedupe_key must be 1-200 characters.")
    if event.scope == "server":
        raise NotificationError("Server announcements are sent with announce(), not notify().")

    target = _recipient(conn, recipient)
    if target is None:
        return None
    name = str(target["username"])

    if event.scope == "collection":
        if not subject or authorize is None:
            raise NotificationError("Collection events need a subject and an authorize callback.")
        if not authorize(name, str(subject)):
            return None
    elif event.scope == "account":
        # Account notices are about the recipient and nobody else.
        subject = name

    if not is_enabled(conn, name, event_key, "in_app"):
        return None

    expires = (datetime.now(timezone.utc) + expires_in) if expires_in else None
    row = conn.execute(
        "INSERT INTO app.notifications "
        "(recipient_username, event_type, category, title, body, link, dedupe_key, subject_username, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (recipient_username, dedupe_key) "
        "WHERE dedupe_key IS NOT NULL AND dismissed_at IS NULL "
        "DO UPDATE SET occurrences = app.notifications.occurrences + 1, "
        "    title = EXCLUDED.title, body = EXCLUDED.body, link = EXCLUDED.link, "
        "    updated_at = now(), read_at = NULL, expires_at = EXCLUDED.expires_at "
        "RETURNING id",
        (name, event_key, event.category, clean_title, clean_body, safe_link,
         dedupe_key, (str(subject) if subject else None), expires),
    ).fetchone()
    return int(row["id"])


def announce(
    conn,
    title: str,
    body: str = "",
    *,
    link: str | None = None,
    expires_in: timedelta | None = None,
) -> int:
    """Send a server-wide announcement to every active account. Returns the count.

    Accounts that switched announcements off are skipped. Callers must already
    have checked that the sender is a superadmin.
    """
    clean_title = clean_text(title, MAX_TITLE)
    if not clean_title:
        raise NotificationError("An announcement needs a title.")
    clean_body = clean_text(body, MAX_BODY, multiline=True)
    safe_link = clean_link(link)
    event = EVENTS["server_announcement"]
    expires = (datetime.now(timezone.utc) + expires_in) if expires_in else None
    key = f"announcement:{uuid.uuid4().hex}"
    cursor = conn.execute(
        "INSERT INTO app.notifications "
        "(recipient_username, event_type, category, title, body, link, dedupe_key, expires_at) "
        "SELECT u.username, 'server_announcement', ?, ?, ?, ?, ?, ? FROM app.users u "
        "WHERE u.active AND NOT EXISTS ("
        "    SELECT 1 FROM app.notification_preferences p "
        "    WHERE p.username = u.username AND p.event_type = 'server_announcement' "
        "      AND p.channel = 'in_app' AND NOT p.enabled)",
        (event.category, clean_title, clean_body, safe_link, key, expires),
    )
    return int(cursor.rowcount)


# ------------------------------------------------------------------ reading
_VISIBLE = "recipient_username = ? AND dismissed_at IS NULL AND (expires_at IS NULL OR expires_at > now())"


def unread_count(conn, username: str) -> int:
    row = conn.execute(
        f"SELECT count(*) AS n FROM app.notifications WHERE {_VISIBLE} AND read_at IS NULL",
        (username,),
    ).fetchone()
    return int(row["n"])


def list_notifications(
    conn,
    username: str,
    *,
    unread_only: bool = False,
    category: str | None = None,
    event: str | None = None,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
) -> tuple[list[dict], int]:
    """Return (rows, total) for one user's visible notifications, newest first."""
    limit = max(1, min(int(limit), MAX_PAGE_SIZE))
    offset = max(0, int(offset))
    where = _VISIBLE
    params: list = [username]
    if unread_only:
        where += " AND read_at IS NULL"
    if category:
        where += " AND category = ?"
        params.append(str(category))
    if event:
        where += " AND event_type = ?"
        params.append(str(event))
    total = int(conn.execute(
        f"SELECT count(*) AS n FROM app.notifications WHERE {where}", tuple(params)
    ).fetchone()["n"])
    rows = conn.execute(
        "SELECT id, event_type, category, title, body, link, occurrences, subject_username, "
        "created_at, updated_at, read_at FROM app.notifications "
        f"WHERE {where} ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
        tuple(params) + (limit, offset),
    ).fetchall()
    return [dict(r) for r in rows], total


def mark_read(conn, username: str, notification_id: int) -> bool:
    row = conn.execute(
        "UPDATE app.notifications SET read_at = coalesce(read_at, now()) "
        "WHERE id = ? AND recipient_username = ? AND dismissed_at IS NULL RETURNING id",
        (int(notification_id), username),
    ).fetchone()
    return row is not None


def mark_all_read(conn, username: str) -> int:
    cursor = conn.execute(
        "UPDATE app.notifications SET read_at = now() "
        "WHERE recipient_username = ? AND read_at IS NULL AND dismissed_at IS NULL",
        (username,),
    )
    return int(cursor.rowcount)


def dismiss(conn, username: str, notification_id: int) -> bool:
    row = conn.execute(
        "UPDATE app.notifications SET dismissed_at = now(), read_at = coalesce(read_at, now()) "
        "WHERE id = ? AND recipient_username = ? AND dismissed_at IS NULL RETURNING id",
        (int(notification_id), username),
    ).fetchone()
    return row is not None


# ------------------------------------------------------------------ housekeeping
def prune(conn, retention_days: int) -> int:
    """Delete expired entries and dismissed or read entries older than the retention window.

    Unread, unexpired entries are never pruned by age. ``retention_days <= 0``
    keeps everything except expired entries.
    """
    removed = int(conn.execute(
        "DELETE FROM app.notifications WHERE expires_at IS NOT NULL AND expires_at <= now()"
    ).rowcount)
    if retention_days and retention_days > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=int(retention_days))
        removed += int(conn.execute(
            "DELETE FROM app.notifications WHERE updated_at < ? "
            "AND (dismissed_at IS NOT NULL OR read_at IS NOT NULL)",
            (cutoff,),
        ).rowcount)
    return removed


def parse_preference_form(form) -> dict[tuple[str, str], bool]:
    """Turn the preferences form into explicit choices for every known event/channel.

    A checkbox named ``pref__<event>__<channel>`` is on when present. Only
    channels that can deliver today are read from the form, so a forged field
    for e-mail or webhooks cannot create a choice the user never saw.
    """
    choices: dict[tuple[str, str], bool] = {}
    for key, event in EVENTS.items():
        for channel in CHANNELS:
            if channel not in AVAILABLE_CHANNELS or channel in event.mandatory_channels:
                continue
            choices[(key, channel)] = f"pref__{key}__{channel}" in form
    return choices


def event_catalog() -> Iterable[EventType]:
    return EVENTS.values()
