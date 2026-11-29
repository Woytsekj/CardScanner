"""Seed deterministic, synthetic fixtures into the isolated PostgreSQL CI database."""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))

from postgres.postgres_db import close_pool, connection, open_pool, run_migrations


def main() -> None:
    expected = os.environ.get("CARD_SCANNER_POSTGRES_EXPECTED_DATABASE", "").strip()
    if expected != "cardscanner_dev":
        raise RuntimeError(
            "Refusing to seed PostgreSQL CI fixtures unless the expected database "
            "is exactly 'cardscanner_dev'."
        )

    if os.environ.get("CARD_SCANNER_DATABASE_BACKEND", "").strip().lower() != "postgres":
        raise RuntimeError(
            "Refusing to seed PostgreSQL CI fixtures unless PostgreSQL app mode is enabled."
        )

    open_pool()
    try:
        # Verify the actual connection target before applying even the schema
        # migrations; an environment variable alone is not a safety boundary.
        with connection() as conn:
            row = conn.execute(
                "SELECT current_database() AS database"
            ).fetchone()
        if row["database"] != expected:
            raise RuntimeError(
                f"Refusing to migrate or seed {row['database']!r}; "
                f"expected {expected!r}."
            )

        run_migrations()
        sql_path = Path(__file__).parent / "fixtures" / "postgres_ci_seed.sql"
        sql = sql_path.read_text(encoding="utf-8")
        with connection() as conn:
            conn.execute(sql, prepare=False)
    finally:
        close_pool()


if __name__ == "__main__":
    main()
