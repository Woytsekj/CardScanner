-- In-app notifications and per-user notification preferences (#66).
-- Each notification belongs to exactly one recipient. Provider delivery
-- (email, Discord, Fluxer) is added later by separate adapters and a queue
-- (#111); nothing here stores provider credentials or destination URLs.
CREATE TABLE app.notifications (
    id                 BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    recipient_username TEXT NOT NULL
        REFERENCES app.users(username) ON DELETE CASCADE ON UPDATE CASCADE,
    event_type         TEXT NOT NULL CHECK (event_type ~ '^[a-z][a-z0-9_]{0,59}$'),
    category           TEXT NOT NULL CHECK (category ~ '^[a-z][a-z0-9_]{0,39}$'),
    title              TEXT NOT NULL CHECK (char_length(title) BETWEEN 1 AND 200),
    body               TEXT NOT NULL DEFAULT '' CHECK (char_length(body) <= 2000),
    -- Same-site paths only, so a notification can never send someone elsewhere.
    link               TEXT CHECK (
        link IS NULL
        OR (link LIKE '/%' AND link NOT LIKE '//%'
            AND link !~ '[[:cntrl:]\\]'
            AND char_length(link) <= 500)
    ),
    -- Repeated events with the same key are grouped into one entry.
    dedupe_key         TEXT CHECK (dedupe_key IS NULL OR char_length(dedupe_key) <= 200),
    occurrences        INTEGER NOT NULL DEFAULT 1 CHECK (occurrences >= 1),
    -- Owner of the collection the event is about (informational).
    subject_username   TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    read_at            TIMESTAMPTZ,
    dismissed_at       TIMESTAMPTZ,
    expires_at         TIMESTAMPTZ
);

CREATE INDEX idx_notifications_inbox
    ON app.notifications (recipient_username, updated_at DESC)
    WHERE dismissed_at IS NULL;

CREATE INDEX idx_notifications_unread
    ON app.notifications (recipient_username)
    WHERE read_at IS NULL AND dismissed_at IS NULL;

-- At most one live (not dismissed) entry per recipient and dedupe key.
CREATE UNIQUE INDEX uq_notifications_live_dedupe
    ON app.notifications (recipient_username, dedupe_key)
    WHERE dedupe_key IS NOT NULL AND dismissed_at IS NULL;

CREATE INDEX idx_notifications_cleanup
    ON app.notifications (updated_at);

-- Only explicit choices are stored. Anything absent uses the event default.
CREATE TABLE app.notification_preferences (
    username   TEXT NOT NULL
        REFERENCES app.users(username) ON DELETE CASCADE ON UPDATE CASCADE,
    event_type TEXT NOT NULL CHECK (event_type ~ '^[a-z][a-z0-9_]{0,59}$'),
    channel    TEXT NOT NULL CHECK (channel IN ('in_app', 'email', 'webhook')),
    enabled    BOOLEAN NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (username, event_type, channel)
);

COMMENT ON TABLE app.notifications IS
    'Per-recipient in-app notifications. Never holds credentials or webhook URLs.';
COMMENT ON TABLE app.notification_preferences IS
    'Explicit per-user, per-event, per-channel choices; defaults live in notifications.py.';
