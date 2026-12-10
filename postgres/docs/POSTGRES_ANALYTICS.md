# PostgreSQL collection analytics

Collection analytics history is stored as daily aggregate snapshots in
`app.collection_value_snapshots` (migration
`postgres/migrations/0014_collection_value_snapshots.sql`).

## What is captured

The worker stores one combined database total per date and one total per
collection (`person_id`). Each row contains the captured value and aggregate
normal/foil/card counts. No card names, printing IDs, or card-level prices are
stored in the snapshot table.

Valuations use CardScanner's current cached TCGCSV price data and the existing
inventory valuation fallback rules at capture time. These are historical
collection valuations: they are not reconstructed later from historical
individual-card prices. Values can therefore change between daily captures as
inventory or current market prices change.

## Worker and schedule

Docker Compose includes the `collection-snapshots` service. In PostgreSQL mode
it captures one snapshot per local calendar day. The default schedule is
03:00 America/New_York. In SQLite mode the service stays idle.

Configuration:

- `COLLECTION_SNAPSHOT_TIMEZONE`: time zone used to define the snapshot day.
- `COLLECTION_SNAPSHOT_HOUR`: local hour, 0–23 (default `3`).
- `COLLECTION_SNAPSHOT_MINUTE`: local minute, 0–59 (default `0`).
- `COLLECTION_SNAPSHOT_CHECK_INTERVAL`: worker schedule check interval in seconds (default `60`).

After deploying and applying migrations, a first snapshot can be captured
immediately with:

```bash
docker compose run --rm --no-deps collection-snapshots python -m postgres.collection_snapshots --once
```

Otherwise the worker creates the first snapshot at the next scheduled run.
History starts at that point; the worker does not backfill past dates.

## API and privacy

`GET /api/analytics/history?range=1y` requires an authenticated CardScanner
session. Supported ranges are `3d`, `1w`, `1m`, `3m`, `6m`, `1y`,
and `all`.

The API obtains the signed-in username from the session, resolves its linked
`app.users.person_id` on the server, and returns only that collection's
history alongside the combined aggregate. The client cannot choose another
collection ID. Responses are marked private/no-store and vary by session
cookie. Public collection visibility does not grant access to personal history;
the history endpoint is not a public endpoint.

The Analytics page reports unavailable history when PostgreSQL is not active,
the first snapshot has not run, or the history service cannot be reached. It
also reports stale snapshots (older than 48 hours) and gaps after the first
recorded day in the selected range. It never interpolates or fabricates missing
daily values.
