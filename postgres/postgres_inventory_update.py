"""PostgreSQL implementation of single-row inventory field updates."""

from __future__ import annotations

from postgres.postgres_app_db import connect_app_database


def update_inventory_field(
    *,
    item_id: int,
    field: str,
    value,
    normalize_finish,
) -> str:
    """Update one MTG inventory row and preserve legacy field semantics.

    Editing a card's finish merges it into an existing matching stack. Stack
    identity follows scanner deduplication: same printing, owner, finish,
    location, deck assignment, and vending status.

    Returns:
        updated
        not_found
        invalid_owner
        deck_not_found
        vending_conflict
    """
    columns = {
        "quantity": "quantity",
        "finish": "finish",
        "location": "location",
        "rarity": "rarity",
    }

    if field not in {"owner", "deck_id", "for_vending", *columns}:
        raise ValueError(f"Unsupported inventory field: {field}")

    # Respect the per-instance expected database (e.g. a named preview DB).
    conn = connect_app_database()

    try:
        # Lock referenced records before locking inventory. This keeps lock
        # ordering consistent with People rename/transfer and deck deletion.
        person_id = None
        if field == "owner":
            person = conn.execute(
                """
                SELECT id
                FROM app.people
                WHERE name = ? AND active = TRUE
                LIMIT 1
                FOR SHARE
                """,
                (value,),
            ).fetchone()

            if not person:
                conn.rollback()
                return "invalid_owner"

            person_id = int(person["id"])

        if field == "deck_id" and value is not None:
            deck = conn.execute(
                """
                SELECT id
                FROM app.decklists
                WHERE id = ? AND game_id = 'mtg'
                FOR KEY SHARE
                """,
                (value,),
            ).fetchone()

            if not deck:
                conn.rollback()
                return "deck_not_found"

        row = conn.execute(
            """
            SELECT id, deck_id, scryfall_id, name, set_code, collector_number,
                   owner, person_id, quantity, finish, location, for_vending
            FROM app.inventory
            WHERE id = ? AND game_id = 'mtg'
            FOR UPDATE
            """,
            (item_id,),
        ).fetchone()

        if not row:
            conn.rollback()
            return "not_found"

        if field == "owner":
            cursor = conn.execute(
                """
                UPDATE app.inventory
                SET owner = ?, person_id = ?
                WHERE id = ? AND game_id = 'mtg'
                """,
                (value, person_id, item_id),
            )

        elif field == "deck_id":
            if value is None:
                cursor = conn.execute(
                    """
                    UPDATE app.inventory
                    SET deck_id = NULL
                    WHERE id = ? AND game_id = 'mtg'
                    """,
                    (item_id,),
                )
            else:
                cursor = conn.execute(
                    """
                    UPDATE app.inventory
                    SET deck_id = ?, for_vending = FALSE
                    WHERE id = ? AND game_id = 'mtg'
                    """,
                    (value, item_id),
                )

        elif field == "for_vending":
            if bool(value) and row["deck_id"] is not None:
                conn.rollback()
                return "vending_conflict"

            cursor = conn.execute(
                """
                UPDATE app.inventory
                SET for_vending = ?
                WHERE id = ? AND game_id = 'mtg'
                """,
                (bool(value), item_id),
            )

        elif field == "finish":
            value = normalize_finish(value)
            current_finish = normalize_finish(row["finish"])

            if current_finish == value:
                cursor = conn.execute(
                    """
                    UPDATE app.inventory
                    SET finish = ?
                    WHERE id = ? AND game_id = 'mtg'
                    """,
                    (value, item_id),
                )
            else:
                scryfall_id = str(row["scryfall_id"] or "").strip()
                if scryfall_id:
                    printing_match = "scryfall_id = ?"
                    printing_args = [scryfall_id]
                    lock_identity = scryfall_id
                else:
                    printing_match = """
                        COALESCE(BTRIM(scryfall_id), '') = ''
                        AND LOWER(BTRIM(name)) = LOWER(BTRIM(?))
                        AND LOWER(BTRIM(COALESCE(set_code, ''))) = LOWER(BTRIM(COALESCE(?, '')))
                        AND LOWER(BTRIM(COALESCE(collector_number, ''))) = LOWER(BTRIM(COALESCE(?, '')))
                    """
                    printing_args = [
                        row["name"],
                        row["set_code"] or "",
                        row["collector_number"] or "",
                    ]
                    lock_identity = "\x1e".join(
                        (
                            str(row["name"] or "").casefold(),
                            str(row["set_code"] or "").casefold(),
                            str(row["collector_number"] or "").casefold(),
                        )
                    )

                owner = str(row["owner"] or "Me")
                location = str(row["location"] or "Free")
                for_vending = bool(row["for_vending"])
                # Use the same advisory lock key as scanner saves for real
                # Scryfall IDs; this prevents a concurrent scan from creating
                # a second normal row while the edit is being merged.
                lock_key = "\x1f".join(
                    (
                        "mtg",
                        lock_identity,
                        owner.casefold(),
                        value.casefold(),
                        location.casefold(),
                        "1" if for_vending else "0",
                    )
                )
                conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
                    (lock_key,),
                )

                matching_rows = conn.execute(
                    f"""
                    SELECT id, quantity
                    FROM app.inventory
                    WHERE game_id = 'mtg'
                      AND id <> ?
                      AND {printing_match}
                      AND LOWER(BTRIM(COALESCE(owner, 'Me'))) = LOWER(BTRIM(COALESCE(?, 'Me')))
                      AND COALESCE(NULLIF(LOWER(BTRIM(finish)), ''), 'normal') = ?
                      AND LOWER(BTRIM(COALESCE(location, 'Free'))) = LOWER(BTRIM(COALESCE(?, 'Free')))
                      AND deck_id IS NOT DISTINCT FROM ?
                      AND COALESCE(for_vending, FALSE) = ?
                    ORDER BY id
                    FOR UPDATE
                    """,
                    (
                        item_id,
                        *printing_args,
                        row["owner"],
                        value,
                        row["location"],
                        row["deck_id"],
                        for_vending,
                    ),
                ).fetchall()

                if matching_rows:
                    destination_id = int(matching_rows[0]["id"])
                    total_quantity = int(row["quantity"] or 0) + sum(
                        int(match["quantity"] or 0) for match in matching_rows
                    )
                    cursor = conn.execute(
                        """
                        UPDATE app.inventory
                        SET quantity = ?, person_id = COALESCE(person_id, ?)
                        WHERE id = ? AND game_id = 'mtg'
                        """,
                        (total_quantity, row["person_id"], destination_id),
                    )

                    # Preserve scan idempotency references when folded rows
                    # are removed; retries should continue resolving to the
                    # surviving inventory row.
                    for duplicate_id in [
                        item_id,
                        *(int(match["id"]) for match in matching_rows[1:]),
                    ]:
                        conn.execute(
                            "UPDATE app.scan_log SET row_id = ? WHERE row_id = ?",
                            (destination_id, duplicate_id),
                        )
                        conn.execute(
                            "DELETE FROM app.inventory WHERE id = ? AND game_id = 'mtg'",
                            (duplicate_id,),
                        )
                else:
                    cursor = conn.execute(
                        """
                        UPDATE app.inventory
                        SET finish = ?
                        WHERE id = ? AND game_id = 'mtg'
                        """,
                        (value, item_id),
                    )

        else:
            # Column names come exclusively from the fixed allowlist above.
            column = columns[field]
            cursor = conn.execute(
                f"""
                UPDATE app.inventory
                SET {column} = ?
                WHERE id = ? AND game_id = 'mtg'
                """,
                (value, item_id),
            )

        if cursor.rowcount != 1:
            conn.rollback()
            return "not_found"

        conn.commit()
        return "updated"

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
