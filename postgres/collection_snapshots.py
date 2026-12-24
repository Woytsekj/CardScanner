"""Daily PostgreSQL collection valuation snapshots and owner-scoped history reads.

Snapshots deliberately store aggregate values only. They are not rebuilt from
card price history: each point preserves the calculated collection total at
the time the worker ran.
"""
from __future__ import annotations

import argparse
import os
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


RANGE_DAYS = {
    "3d": 3,
    "1w": 7,
    "1m": 30,
    "3m": 90,
    "6m": 180,
    "1y": 365,
    "all": None,
}


def _local_timezone():
    name = os.environ.get("COLLECTION_SNAPSHOT_TIMEZONE") or os.environ.get(
        "DISPLAY_TIMEZONE", "America/New_York"
    )
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def _complete_series(
    rows: list[dict], *, start_date: date | None, expected_end: date
) -> bool:
    """Check gaps only after the first available snapshot in the selected range."""
    if not rows:
        return False
    first = date.fromisoformat(str(rows[0]["date"]))
    last = date.fromisoformat(str(rows[-1]["date"]))
    # History is intentionally not backfilled. The first recorded snapshot is
    # the start of coverage even when the selected range begins much earlier.
    expected_start = max(start_date, first) if start_date else first
    expected_days = (expected_end - expected_start).days + 1
    if expected_days <= 0 or last != expected_end:
        return False
    return len(rows) == expected_days


def fetch_analytics_history(*, username: str, range_key: str = "1y") -> dict:
    """Return combined history and only the requesting account's own history."""
    range_key = str(range_key or "1y").strip().lower()
    if range_key not in RANGE_DAYS:
        raise ValueError("Unsupported analytics history range")

    from postgres.postgres_app_db import connect_app_database

    local_now = datetime.now(_local_timezone())
    today = local_now.date()
    snapshot_hour = max(0, min(23, int(os.environ.get("COLLECTION_SNAPSHOT_HOUR", "3"))))
    snapshot_minute = max(0, min(59, int(os.environ.get("COLLECTION_SNAPSHOT_MINUTE", "0"))))
    scheduled_today = local_now.replace(
        hour=snapshot_hour, minute=snapshot_minute, second=0, microsecond=0
    )
    expected_end = today if local_now >= scheduled_today else today - timedelta(days=1)
    days = RANGE_DAYS[range_key]
    start_date = today - timedelta(days=days - 1) if days else None

    conn = connect_app_database()
    try:
        account = conn.execute(
            """
            SELECT person_id
            FROM app.users
            WHERE lower(username) = lower(?) AND active IS TRUE
            """,
            (username,),
        ).fetchone()
        person_id = int(account["person_id"]) if account and account.get("person_id") is not None else None

        date_filter = "AND snapshot_date >= ?" if start_date else ""
        params = (start_date,) if start_date else ()
        combined_rows = conn.execute(
            f"""
            SELECT snapshot_date, captured_at, total_value, card_count, normal_count, foil_count
            FROM app.collection_value_snapshots
            WHERE scope = 'combined' {date_filter}
            ORDER BY snapshot_date
            """,
            params,
        ).fetchall()

        personal_rows = []
        if person_id is not None:
            personal_params = (person_id, start_date) if start_date else (person_id,)
            personal_rows = conn.execute(
                f"""
                SELECT snapshot_date, captured_at, total_value, card_count, normal_count, foil_count
                FROM app.collection_value_snapshots
                WHERE scope = 'collection' AND person_id = ? {date_filter}
                ORDER BY snapshot_date
                """,
                personal_params,
            ).fetchall()

        latest = conn.execute(
            """
            SELECT MAX(captured_at) AS captured_at
            FROM app.collection_value_snapshots
            WHERE scope = 'combined'
            """
        ).fetchone()
    finally:
        conn.close()

    def serialize(rows):
        result = []
        for row in rows:
            captured = row["captured_at"]
            result.append({
                "date": row["snapshot_date"].isoformat(),
                "captured_at": captured.isoformat() if captured else None,
                "value": float(row["total_value"] or 0),
                "cards": int(row["card_count"] or 0),
                "normal": int(row["normal_count"] or 0),
                "foil": int(row["foil_count"] or 0),
            })
        return result

    combined = serialize(combined_rows)
    personal = serialize(personal_rows)
    latest_at = latest["captured_at"] if latest else None
    if latest_at and latest_at.tzinfo is None:
        latest_at = latest_at.replace(tzinfo=timezone.utc)
    stale = latest_at is None or (
        datetime.now(timezone.utc) - latest_at.astimezone(timezone.utc)
    ) > timedelta(hours=48)

    return {
        "available": True,
        "range": range_key,
        "combined": combined,
        "personal": personal,
        "personal_available": person_id is not None,
        "combined_complete": _complete_series(combined, start_date=start_date, expected_end=(
            today if any(point["date"] == today.isoformat() for point in combined) else expected_end
        )),
        "personal_complete": _complete_series(personal, start_date=start_date, expected_end=(
            today if any(point["date"] == today.isoformat() for point in personal) else expected_end
        )),
        "history_start": combined[0]["date"] if combined else None,
        "history_end": combined[-1]["date"] if combined else None,
        "expected_through": expected_end.isoformat(),
        "latest_snapshot_at": latest_at.isoformat() if latest_at else None,
        "stale": stale,
    }


def capture_daily_snapshot() -> dict:
    """Capture the current combined value and each collection's aggregate."""
    from app import card_value, get_tcg_prices, normalize_finish, parse_qty
    from postgres.postgres_app_db import connect_app_database
    from postgres.postgres_inventory import fetch_inventory_summary_rows
    from postgres.postgres_db import connection

    prices = get_tcg_prices()
    read_conn = connect_app_database()
    try:
        # Keep the inventory rows and collection list on one MVCC snapshot. A
        # concurrent inventory edit cannot make the combined and personal values
        # describe different moments in time.
        read_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        rows = fetch_inventory_summary_rows(
            read_conn, "", "", "", "date", "desc"
        )
        people = read_conn.execute(
            "SELECT id FROM app.people ORDER BY id"
        ).fetchall()
        collection_ids = [int(row["id"]) for row in people]
    finally:
        read_conn.close()

    totals = {
        person_id: {"value": 0.0, "cards": 0, "normal": 0, "foil": 0}
        for person_id in collection_ids
    }
    combined = {"value": 0.0, "cards": 0, "normal": 0, "foil": 0}

    for source in rows:
        row = dict(source)
        finish = "normal" if normalize_finish(row.get("finish")) == "normal" else "foil"
        quantity = parse_qty(row.get("quantity"))
        unit_value = card_value(row, prices)[2]
        row_value = unit_value * quantity

        combined["value"] += row_value
        combined["cards"] += quantity
        combined[finish] += quantity

        raw_person_id = row.get("person_id")
        if raw_person_id is not None:
            person_id = int(raw_person_id)
            target = totals.setdefault(
                person_id, {"value": 0.0, "cards": 0, "normal": 0, "foil": 0}
            )
            target["value"] += row_value
            target["cards"] += quantity
            target[finish] += quantity

    now = datetime.now(timezone.utc)
    snapshot_day = now.astimezone(_local_timezone()).date()
    combined["value"] = round(combined["value"], 2)

    with connection() as write_conn:
        write_conn.execute(
            """
            INSERT INTO app.collection_value_snapshots
                (snapshot_date, captured_at, scope, person_id, total_value,
                 card_count, normal_count, foil_count)
            VALUES (%s, %s, 'combined', NULL, %s, %s, %s, %s)
            ON CONFLICT (snapshot_date) WHERE scope = 'combined'
            DO UPDATE SET
                captured_at = EXCLUDED.captured_at,
                total_value = EXCLUDED.total_value,
                card_count = EXCLUDED.card_count,
                normal_count = EXCLUDED.normal_count,
                foil_count = EXCLUDED.foil_count
            """,
            (
                snapshot_day, now, combined["value"], combined["cards"],
                combined["normal"], combined["foil"],
            ),
        )
        for person_id, value in totals.items():
            write_conn.execute(
                """
                INSERT INTO app.collection_value_snapshots
                    (snapshot_date, captured_at, scope, person_id, total_value,
                     card_count, normal_count, foil_count)
                VALUES (%s, %s, 'collection', %s, %s, %s, %s, %s)
                ON CONFLICT (snapshot_date, person_id) WHERE scope = 'collection'
                DO UPDATE SET
                    captured_at = EXCLUDED.captured_at,
                    total_value = EXCLUDED.total_value,
                    card_count = EXCLUDED.card_count,
                    normal_count = EXCLUDED.normal_count,
                    foil_count = EXCLUDED.foil_count
                """,
                (
                    snapshot_day, now, person_id, round(value["value"], 2),
                    value["cards"], value["normal"], value["foil"],
                ),
            )

    return {
        "snapshot_date": snapshot_day.isoformat(),
        "collections": len(totals),
        "combined_cards": combined["cards"],
        "combined_value": combined["value"],
    }


def _initialize_database() -> None:
    from postgres.postgres_app_startup import initialize_postgres_worker
    initialize_postgres_worker()


def run_scheduler(*, run_once: bool = False) -> None:
    backend = os.environ.get("CARD_SCANNER_DATABASE_BACKEND", "sqlite").strip().lower()
    if backend != "postgres":
        if run_once:
            raise RuntimeError("Collection snapshots require PostgreSQL mode")
        print("[SNAPSHOTS] PostgreSQL mode is disabled; worker is idle", flush=True)
        while True:
            time.sleep(max(30, int(os.environ.get("COLLECTION_SNAPSHOT_CHECK_INTERVAL", "60"))))

    while True:
        try:
            _initialize_database()
            break
        except Exception as exc:
            if run_once:
                raise
            print(f"[SNAPSHOTS] PostgreSQL initialization failed; retrying: {exc}", flush=True)
            time.sleep(max(30, int(os.environ.get("COLLECTION_SNAPSHOT_CHECK_INTERVAL", "60"))))

    if run_once:
        print(f"[SNAPSHOTS] {capture_daily_snapshot()}", flush=True)
        return

    hour = max(0, min(23, int(os.environ.get("COLLECTION_SNAPSHOT_HOUR", "3"))))
    minute = max(0, min(59, int(os.environ.get("COLLECTION_SNAPSHOT_MINUTE", "0"))))
    interval = max(15, int(os.environ.get("COLLECTION_SNAPSHOT_CHECK_INTERVAL", "60")))
    last_run_date = None
    print(
        f"[SNAPSHOTS] Daily collection snapshots scheduled for {hour:02d}:{minute:02d} "
        f"{_local_timezone().key}",
        flush=True,
    )
    while True:
        now = datetime.now(_local_timezone())
        scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now >= scheduled and now.date() != last_run_date:
            try:
                print(f"[SNAPSHOTS] {capture_daily_snapshot()}", flush=True)
                last_run_date = now.date()
            except Exception as exc:
                print(f"[SNAPSHOTS] Snapshot failed; will retry: {exc}", flush=True)
        time.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Capture daily CardScanner collection-value snapshots")
    parser.add_argument("--once", action="store_true", help="Capture one snapshot and exit")
    args = parser.parse_args()
    run_scheduler(run_once=args.once)


if __name__ == "__main__":
    main()
