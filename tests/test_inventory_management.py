"""Regression tests for independent storage, deck assignment, and vending flags.

All tests use temporary SQLite databases. They never open the user's live database
or access Scryfall/TCGCSV.
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
from pathlib import Path

_IMPORT_DATA_DIR = tempfile.mkdtemp(prefix="cardscanner-inventory-test-import-")
os.environ["DATA_DIR"] = _IMPORT_DATA_DIR
os.environ["REQUIRE_LOGIN"] = "1"
os.environ["SESSION_SECRET"] = "unit-test-session-secret-0123456789-this-is-not-production"
os.environ["ADMIN_USERNAME"] = "ci-admin"
os.environ["ADMIN_PASSWORD"] = "unit-test-admin-password-0123456789"
os.environ["TRUSTED_HOSTS"] = "localhost,127.0.0.1"
os.environ["LOCAL_HOSTS"] = "localhost,127.0.0.1"
os.environ["PUBLIC_HOSTNAME"] = "localhost"
os.environ["PUBLIC_HTTPS"] = "0"

import app as app_module  # noqa: E402


class InventoryManagementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cardscanner-inventory-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        app_module.DB_INV = self.root / "mtg_inventory.db"
        app_module.DB_ART = self.root / "missing-art.db"
        app_module.PRICES_FILE = self.root / "tcg_prices.json"
        app_module.PRICE_META_FILE = self.root / "price_sync.json"
        app_module._PRICE_CACHE = {"key": None, "prices": {}}
        app_module._AUTH_READY = False
        app_module.migrate_db()
        # Most legacy inventory/deck regression tests exercise the unrestricted
        # administrative workflows. Keep their fixture account explicitly
        # Superadmin; dedicated hierarchy tests create scoped Admin/User accounts.
        conn = self.connect()
        app_module.ensure_people_and_auth(conn)
        conn.execute(
            """
            INSERT INTO users(
                username, password_hash, is_admin, role, is_superadmin, active
            )
            VALUES('ci-admin', 'unused-test-password-hash', 1, 'superadmin', 1, 1)
            ON CONFLICT(username) DO UPDATE SET
                is_admin=1, is_superadmin=1, role='superadmin', active=1
            """
        )
        conn.commit()
        conn.close()
        self.client = app_module.app.test_client()
        self.csrf = "unit-test-csrf-token-012345678901234567890"
        with self.client.session_transaction() as session:
            session["username"] = "ci-admin"
            session["csrf_token"] = self.csrf

    def connect(self) -> sqlite3.Connection:
        return app_module.connect_inventory()

    def add_card(
        self,
        name: str,
        *,
        owner: str = "Me",
        location: str = "Free",
        set_code: str = "tst",
        collector_number: str = "1",
        scryfall_id: str | None = None,
        finish: str = "normal",
        quantity: int = 1,
        deck_id: int | None = None,
        for_vending: int = 0,
        rarity: str = "Rare",
    ) -> int:
        conn = self.connect()
        cur = conn.execute(
            """INSERT INTO inventory
               (scryfall_id,name,set_code,rarity,price,scan_time,quantity,owner,finish,
                collector_number,tcgplayer_id,location,deck_id,for_vending)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (scryfall_id or f"sid-{name.replace(' ', '-').lower()}", name, set_code,
             rarity, "1.00", datetime.now(timezone.utc).isoformat(), quantity, owner,
             finish, collector_number, None, location, deck_id, for_vending),
        )
        item_id = int(cur.lastrowid)
        conn.commit()
        conn.close()
        return item_id

    def add_deck(self, name: str = "Deck Alpha") -> int:
        conn = self.connect()
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            "INSERT INTO decklists(name,source,source_url,created_at,updated_at) VALUES(?,?,?,?,?)",
            (name, "manual", None, now, now),
        )
        deck_id = int(cur.lastrowid)
        conn.commit()
        conn.close()
        return deck_id

    def post_json(self, path: str, payload: dict):
        return self.client.post(
            path,
            json=payload,
            headers={"X-CSRFToken": self.csrf},
            base_url="http://localhost",
        )

    def test_legacy_migration_marks_free_pool_for_vending_and_preserves_deck_links(self) -> None:
        legacy_db = self.root / "legacy.db"
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(legacy_db) as conn:
            conn.execute(
                """CREATE TABLE inventory (
                    id INTEGER PRIMARY KEY, scryfall_id TEXT, name TEXT NOT NULL,
                    set_code TEXT, rarity TEXT, price TEXT DEFAULT '0.00',
                    scan_time TEXT DEFAULT CURRENT_TIMESTAMP, quantity INTEGER DEFAULT 1,
                    owner TEXT DEFAULT 'Me', finish TEXT DEFAULT 'normal',
                    collector_number TEXT, tcgplayer_id TEXT, location TEXT DEFAULT 'Free'
                )"""
            )
            conn.execute(
                """CREATE TABLE decklists (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'manual',
                    source_url TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                )"""
            )
            conn.execute(
                "INSERT INTO decklists(id,name,source,created_at,updated_at) VALUES(1,?,?,?,?)",
                ("Legacy Deck", "manual", now, now),
            )
            conn.executemany(
                "INSERT INTO inventory(id,name,owner,location,quantity,finish) VALUES(?,?,?,?,?,?)",
                [(1, "Free Pool Card", "Friend", "Free", 2, "normal"),
                 (2, "Legacy Assigned Card", "Friend", "Legacy Deck", 1, "normal")],
            )
        original_db = app_module.DB_INV
        original_auth = app_module._AUTH_READY
        try:
            app_module.DB_INV = legacy_db
            app_module._AUTH_READY = False
            app_module.migrate_db()
            with sqlite3.connect(legacy_db) as conn:
                rows = conn.execute(
                    "SELECT id,deck_id,for_vending FROM inventory ORDER BY id"
                ).fetchall()
                self.assertEqual(rows[0][1], None)
            self.assertEqual(rows[0][2], 1, "legacy Free-pool row should default to vending")
            self.assertEqual(rows[1][1], 1, "legacy location matching a deck name should migrate once")
            self.assertEqual(rows[1][2], 0, "deck-assigned rows should not be sellable")
            # A second migration must not undo an administrator opting out of vending.
            with sqlite3.connect(legacy_db) as conn:
                conn.execute("UPDATE inventory SET for_vending=0 WHERE id=1")
            app_module.migrate_db()
            with sqlite3.connect(legacy_db) as conn:
                self.assertEqual(conn.execute("SELECT for_vending FROM inventory WHERE id=1").fetchone()[0], 0)
        finally:
            app_module.DB_INV = original_db
            app_module._AUTH_READY = original_auth

    def test_new_cards_in_free_are_not_automatically_marked_for_vending(self) -> None:
        response = self.client.post(
            "/admin/manual_add",
            data={"name": "New Free Pool Card", "owner": "Me", "location": "Free", "quantity": "1", "csrf_token": self.csrf},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        row = conn.execute("SELECT location,for_vending FROM inventory WHERE name='New Free Pool Card'").fetchone()
        conn.close()
        self.assertEqual(row["location"], "Free")
        self.assertEqual(row["for_vending"], 0, "new Free-pool rows should require an explicit vending opt-in")

    def test_scanner_does_not_merge_new_pool_copies_into_vending_stock(self) -> None:
        self.add_card("Scanned Printing", owner="Me", location="Free", scryfall_id="sid-scanned", quantity=3, for_vending=1)
        result = app_module.insert_or_increment_scan({
            "scryfall_id": "sid-scanned", "name": "Scanned Printing", "owner": "Me",
            "location": "Free", "quantity": 1, "finish": "normal", "tcgplayer_id": "987654",
        })
        self.assertTrue(result["success"])
        conn = self.connect()
        rows = conn.execute(
            "SELECT quantity,for_vending FROM inventory WHERE scryfall_id='sid-scanned' ORDER BY for_vending"
        ).fetchall()
        conn.close()
        self.assertEqual([(row["quantity"], row["for_vending"]) for row in rows], [(1, 0), (3, 1)])

    def test_manual_add_does_not_merge_new_pool_copies_into_vending_stock(self) -> None:
        self.add_card("Same Printing", owner="Me", location="Free", scryfall_id="sid-same", quantity=2, for_vending=1)
        response = self.client.post(
            "/admin/manual_add",
            data={"name": "Same Printing", "owner": "Me", "location": "Free", "quantity": "1", "scryfall_id": "sid-same", "set_code": "tst", "csrf_token": self.csrf},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        rows = conn.execute(
            "SELECT quantity,for_vending FROM inventory WHERE scryfall_id='sid-same' ORDER BY for_vending"
        ).fetchall()
        conn.close()
        self.assertEqual([(row["quantity"], row["for_vending"]) for row in rows], [(1, 0), (2, 1)])

    def test_bulk_marks_friend_cards_in_multiple_locations_for_vending(self) -> None:
        ids = [
            self.add_card("Friend Binder Card", owner="Nick", location="Binder 2", for_vending=0),
            self.add_card("Friend Box Card", owner="Nick", location="Storage Box 4", for_vending=0),
        ]
        response = self.post_json("/admin/inventory/bulk-update", {"ids": ids, "for_vending": "1"})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["updated"], 2)
        conn = self.connect()
        rows = conn.execute("SELECT location,for_vending FROM inventory WHERE id IN (?,?) ORDER BY id", ids).fetchall()
        conn.close()
        self.assertEqual([(r["location"], r["for_vending"]) for r in rows], [("Binder 2", 1), ("Storage Box 4", 1)])
        vending_rows, *_ = app_module.inventory_rows("", "", "", "date", "desc", "", "", "", "yes")
        vending_ids = {int(row["id"]) for row in vending_rows}
        self.assertTrue(set(ids).issubset(vending_ids), "vending must include explicitly enabled cards outside Free")

    def test_bulk_rejects_vending_for_deck_assigned_cards(self) -> None:
        deck_id = self.add_deck()
        card_id = self.add_card("Deck Card", location="Binder 3", deck_id=deck_id)
        response = self.post_json("/admin/inventory/bulk-update", {"ids": [card_id], "for_vending": "1"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("assigned to decks", response.get_json()["error"])

    def test_bulk_can_unassign_and_mark_vending_in_one_operation(self) -> None:
        deck_id = self.add_deck()
        card_id = self.add_card("Unassign to Sell", location="Binder 1", deck_id=deck_id)
        response = self.post_json(
            "/admin/inventory/bulk-update",
            {"ids": [card_id], "deck_id": "none", "for_vending": "1"},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        conn = self.connect()
        row = conn.execute("SELECT deck_id,location,for_vending FROM inventory WHERE id=?", (card_id,)).fetchone()
        conn.close()
        self.assertIsNone(row["deck_id"])
        self.assertEqual(row["location"], "Binder 1")
        self.assertEqual(row["for_vending"], 1)

    def test_owner_transfer_does_not_merge_rows_with_different_vending_flags(self) -> None:
        conn = self.connect()
        conn.execute("INSERT OR IGNORE INTO people(name,active) VALUES('Nick',1)")
        conn.commit()
        conn.close()
        self.add_card("Shared Printing", owner="Nick", location="Binder 2", scryfall_id="sid-shared", quantity=2, for_vending=1)
        self.add_card("Shared Printing", owner="Me", location="Binder 2", scryfall_id="sid-shared", quantity=1, for_vending=0)
        conn = self.connect()
        nick = conn.execute("SELECT id FROM people WHERE name='Nick'").fetchone()
        conn.close()
        response = self.client.post(
            f"/admin/people/{nick['id']}/delete",
            data={"transfer_to": "Me", "csrf_token": self.csrf},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        rows = conn.execute(
            "SELECT quantity,for_vending FROM inventory WHERE owner='Me' AND scryfall_id='sid-shared' ORDER BY for_vending"
        ).fetchall()
        conn.close()
        self.assertEqual([(row["quantity"], row["for_vending"]) for row in rows], [(1, 0), (2, 1)])

    def test_location_edit_does_not_assign_deck_by_name(self) -> None:
        self.add_deck("Deck Alpha")
        card_id = self.add_card("Storage Card", location="Binder 1")
        response = self.post_json("/update", {"id": card_id, "field": "location", "value": "Deck Alpha"})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        conn = self.connect()
        row = conn.execute("SELECT location,deck_id FROM inventory WHERE id=?", (card_id,)).fetchone()
        conn.close()
        self.assertEqual(row["location"], "Deck Alpha")
        self.assertIsNone(row["deck_id"], "a storage label that resembles a deck must not assign membership")

    def test_deck_comparison_uses_deck_id_and_not_storage_location(self) -> None:
        deck_id = self.add_deck()
        conn = self.connect()
        conn.execute(
            "INSERT INTO deck_cards(deck_id,name,quantity,scryfall_id,set_code,collector_number,category,finish) VALUES(?,?,?,?,?,?,?,?)",
            (deck_id, "Deck Card", 3, "sid-deck-card", "tst", "1", "Mainboard", "normal"),
        )
        conn.commit()
        conn.close()
        self.add_card("Deck Card", owner="Friend", location="Deck Alpha", scryfall_id="sid-deck-card", deck_id=deck_id, quantity=1, for_vending=0)
        self.add_card("Deck Card", owner="Friend", location="Long-term Storage", scryfall_id="sid-deck-card", quantity=1, for_vending=0)
        self.add_card("Deck Card", owner="Friend", location="Binder 9", scryfall_id="sid-deck-card", quantity=1, for_vending=0)
        comparison, stats = app_module.deck_comparison(deck_id, "Friend")
        self.assertEqual(comparison[0]["assigned"], 1)
        self.assertEqual(comparison[0]["free_available"], 2)
        self.assertEqual(comparison[0]["missing"], 0)
        self.assertEqual(stats["owned"], 3)

    def test_scryfall_style_filter_and_numeric_set_collector_sort(self) -> None:
        # Two cards prove numeric collector ordering within the same set.
        id10 = self.add_card("Red Green Creature 10", set_code="mh3", collector_number="10", scryfall_id="sid-mh3-10")
        id2 = self.add_card("Red Green Creature 2", set_code="mh3", collector_number="2", scryfall_id="sid-mh3-2")
        conn = self.connect()
        for sid, name, number in [
            ("sid-mh3-10", "Red Green Creature 10", 10),
            ("sid-mh3-2", "Red Green Creature 2", 2),
        ]:
            conn.execute(
                """INSERT INTO card_metadata
                   (scryfall_id,name,type_line,colors_json,colors_text,color_identity_json,mana_value,mana_cost,oracle_text,oracle_id,legalities_json,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, name, "Creature", '["R","G"]', "RG", '["R","G"]', 2, "{R}{G}", "Draw a card.", None, "{}", datetime.now(timezone.utc).isoformat()),
            )
        conn.commit()
        conn.close()
        rows, *_ = app_module.inventory_rows(
            'set:mh3 t:creature c:rg o:"draw a card" r>=rare order:set direction:asc',
            "", "", "date", "desc",
        )
        self.assertEqual([row["id"] for row in rows], [id2, id10])

    def test_bulk_update_can_change_owner_for_selected_rows(self) -> None:
        conn = self.connect()
        conn.execute("INSERT OR IGNORE INTO people(name,active) VALUES('Jonathan',1)")
        conn.commit()
        conn.close()
        ids = [
            self.add_card("Bulk Owner A", owner="Me", location="Binder 1", for_vending=1),
            self.add_card("Bulk Owner B", owner="Me", location="Storage Box", for_vending=1),
        ]
        response = self.post_json("/admin/inventory/bulk-update", {"ids": ids, "owner": "Jonathan"})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        conn = self.connect()
        rows = conn.execute("SELECT owner,location,for_vending FROM inventory WHERE id IN (?,?) ORDER BY id", ids).fetchall()
        conn.close()
        self.assertEqual([(r["owner"], r["location"], r["for_vending"]) for r in rows], [
            ("Jonathan", "Binder 1", 1), ("Jonathan", "Storage Box", 1),
        ])

    def test_superadmin_can_link_account_to_person_and_set_default_collection(self) -> None:
        conn = self.connect()
        conn.execute("INSERT OR IGNORE INTO people(name,active) VALUES('Jonathan',1)")
        conn.execute("INSERT OR IGNORE INTO people(name,active) VALUES('Nick',1)")
        person_id = int(conn.execute("SELECT id FROM people WHERE name='Jonathan'").fetchone()[0])
        conn.execute(
            "INSERT INTO users(username,password_hash,is_admin,role,is_superadmin,active) VALUES(?,?,?,?,?,1)",
            ("jonathan-login", app_module.generate_password_hash("linked-user-password-123"), 1, "admin", 0),
        )
        conn.commit()
        conn.close()
        self.add_card("Jonathan Collection Card", owner="Jonathan")
        self.add_card("Nick Collection Card", owner="Nick")
        self.add_card("Jonathan Vending Card", owner="Jonathan", for_vending=1)
        self.add_card("Nick Vending Card", owner="Nick", for_vending=1)

        response = self.client.post(
            "/admin/users/jonathan-login/person",
            data={"person_id": str(person_id), "csrf_token": self.csrf},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        linked = conn.execute("SELECT person_id FROM users WHERE username='jonathan-login'").fetchone()
        conn.close()
        self.assertEqual(linked["person_id"], person_id)

        # On the next request, this account defaults to its mapped Person rather than another owner's inventory.
        with self.client.session_transaction() as session:
            session.clear()
            session["username"] = "jonathan-login"
            session["csrf_token"] = "linked-account-csrf-token-0123456789"
        inventory_response = self.client.get("/", base_url="http://localhost")
        self.assertEqual(inventory_response.status_code, 200)
        page = inventory_response.get_data(as_text=True)
        self.assertIn("Jonathan Collection Card", page)
        self.assertNotIn("Nick Collection Card", page)

        vending_response = self.client.get("/vending", base_url="http://localhost")
        self.assertEqual(vending_response.status_code, 200)
        vending_page = vending_response.get_data(as_text=True)
        self.assertIn("Jonathan Vending Card", vending_page)
        self.assertIn("Nick Vending Card", vending_page, "vending is shared across owners by default")

        deck_id = self.add_deck("Jonathan Deck")
        deck_conn = self.connect()
        deck_conn.execute(
            "UPDATE decklists SET person_name='Jonathan' WHERE id=?",
            (deck_id,),
        )
        deck_conn.commit()
        deck_conn.close()
        deck_response = self.client.get(f"/decks/{deck_id}", base_url="http://localhost")
        self.assertEqual(deck_response.status_code, 200)
        deck_page = deck_response.get_data(as_text=True)
        self.assertIn('<option value="Jonathan" selected>', deck_page)

    def test_accounts_always_keep_one_collection_and_assigned_collection_cannot_be_deleted(self) -> None:
        conn = self.connect()
        conn.execute(
            "INSERT INTO users(username,password_hash,is_admin,role,is_superadmin,active) VALUES(?,?,?,?,?,1)",
            ("collection-owner", app_module.generate_password_hash("collection-owner-password"), 0, "user", 0),
        )
        owner = conn.execute(
            "SELECT person_id FROM users WHERE username='collection-owner'"
        ).fetchone()
        self.assertIsNotNone(owner["person_id"])
        original_person_id = int(owner["person_id"])
        conn.commit()
        conn.close()

        # A blank assignment creates a replacement collection; it never unlinks.
        response = self.client.post(
            "/admin/users/collection-owner/person",
            data={"person_id": "", "csrf_token": self.csrf},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        updated = conn.execute(
            "SELECT person_id FROM users WHERE username='collection-owner'"
        ).fetchone()
        self.assertIsNotNone(updated["person_id"])
        self.assertNotEqual(int(updated["person_id"]), original_person_id)
        assigned_person_id = int(updated["person_id"])
        conn.commit()
        conn.close()

        blocked = self.client.post(
            f"/admin/people/{assigned_person_id}/delete",
            data={"csrf_token": self.csrf},
            base_url="http://localhost",
        )
        self.assertEqual(blocked.status_code, 302)
        conn = self.connect()
        still_assigned = conn.execute(
            "SELECT person_id FROM users WHERE username='collection-owner'"
        ).fetchone()
        still_exists = conn.execute(
            "SELECT id FROM people WHERE id=?", (assigned_person_id,)
        ).fetchone()
        conn.close()
        self.assertEqual(int(still_assigned["person_id"]), assigned_person_id)
        self.assertIsNotNone(still_exists)

    def test_admin_can_create_user_with_an_unassigned_collection(self) -> None:
        unassigned_name = "Unassigned For Managed User"
        conn = self.connect()
        conn.execute(
            "INSERT INTO people(name,active) VALUES(?,1)",
            (unassigned_name,),
        )
        unassigned_id = int(conn.execute(
            "SELECT id FROM people WHERE name=?", (unassigned_name,)
        ).fetchone()[0])
        conn.execute(
            """
            INSERT INTO users(
                username,password_hash,is_admin,role,is_superadmin,active,manager_username
            ) VALUES(?,?,?,?,?,1,?)
            """,
            (
                "middle-admin",
                app_module.generate_password_hash("middle-admin-password"),
                1, "admin", 0, "ci-admin",
            ),
        )
        middle_admin_person_id = int(conn.execute(
            "SELECT person_id FROM users WHERE username='middle-admin'"
        ).fetchone()[0])
        conn.commit()
        conn.close()

        admin_client = app_module.app.test_client()
        with admin_client.session_transaction() as session:
            session["username"] = "middle-admin"
            session["csrf_token"] = self.csrf

        page = admin_client.get("/admin", base_url="http://localhost")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        create_start = html.index('action="/admin/users"')
        create_end = html.index("</form>", create_start)
        create_form = html[create_start:create_end]
        self.assertIn(f'value="{unassigned_id}"', create_form)
        self.assertNotIn(f'value="{middle_admin_person_id}"', create_form)

        created_username = "managed-from-unassigned"
        response = admin_client.post(
            "/admin/users",
            data={
                "csrf_token": self.csrf,
                "username": created_username,
                "password": "managed-user-password",
                "person_id": str(unassigned_id),
            },
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        created = conn.execute(
            "SELECT role,manager_username,person_id FROM users WHERE username=?",
            (created_username,),
        ).fetchone()
        conn.close()
        self.assertEqual(created["role"], "user")
        self.assertEqual(created["manager_username"], "middle-admin")
        self.assertEqual(int(created["person_id"]), unassigned_id)

    def test_regular_user_can_only_view_and_edit_assigned_collections(self) -> None:
        conn = self.connect()
        my_person = conn.execute("SELECT id FROM people WHERE name='Me'").fetchone()
        friend_person = conn.execute("SELECT id FROM people WHERE name='Friend'").fetchone()
        self.assertIsNotNone(my_person)
        self.assertIsNotNone(friend_person)
        conn.execute(
            """INSERT INTO users(
                username,password_hash,is_admin,role,is_superadmin,active,
                person_id,manager_username
            ) VALUES(?,?,?,?,?,1,?,?)""",
            (
                "normal-collector",
                app_module.generate_password_hash("normal-user-password-123"),
                0, "user", 0, int(my_person["id"]), "ci-admin",
            ),
        )
        conn.commit()
        conn.close()

        own_id = self.add_card("Only My Card", owner="Me")
        foreign_id = self.add_card("Other Person Card", owner="Friend")
        user_client = app_module.app.test_client()
        with user_client.session_transaction() as session:
            session["username"] = "normal-collector"
            session["csrf_token"] = "normal-user-csrf-token-0123456789"

        page = user_client.get("/", base_url="http://localhost")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("Only My Card", html)
        self.assertNotIn("Other Person Card", html)

        other_collection = user_client.get("/?owner=Friend", base_url="http://localhost")
        self.assertEqual(other_collection.status_code, 200)
        self.assertNotIn("Other Person Card", other_collection.get_data(as_text=True))

        own_update = user_client.post(
            "/update",
            json={"id": own_id, "field": "quantity", "value": 2},
            headers={"X-CSRFToken": "normal-user-csrf-token-0123456789"},
            base_url="http://localhost",
        )
        self.assertEqual(own_update.status_code, 200, own_update.get_data(as_text=True))
        foreign_update = user_client.post(
            "/update",
            json={"id": foreign_id, "field": "quantity", "value": 99},
            headers={"X-CSRFToken": "normal-user-csrf-token-0123456789"},
            base_url="http://localhost",
        )
        self.assertEqual(foreign_update.status_code, 403)

        mixed_bulk = user_client.post(
            "/admin/inventory/bulk-update",
            json={"ids": [own_id, foreign_id], "location": "Binder"},
            headers={"X-CSRFToken": "normal-user-csrf-token-0123456789"},
            base_url="http://localhost",
        )
        self.assertEqual(mixed_bulk.status_code, 403)

        export = user_client.get("/export_csv", base_url="http://localhost")
        self.assertEqual(export.status_code, 200)
        exported = export.get_data(as_text=True)
        self.assertIn("Only My Card", exported)
        self.assertNotIn("Other Person Card", exported)

    def test_public_collections_are_opt_in_read_only_and_owner_controlled(self) -> None:
        conn = self.connect()
        conn.execute("INSERT OR IGNORE INTO people(name,active) VALUES('Me',1)")
        conn.execute("INSERT OR IGNORE INTO people(name,active) VALUES('Friend',1)")
        conn.execute("INSERT OR IGNORE INTO people(name,active) VALUES('Private Stranger',1)")
        my_person = int(conn.execute(
            "SELECT id FROM people WHERE name='Me'"
        ).fetchone()[0])
        public_person = int(conn.execute(
            "SELECT id FROM people WHERE name='Friend'"
        ).fetchone()[0])
        private_person = int(conn.execute(
            "SELECT id FROM people WHERE name='Private Stranger'"
        ).fetchone()[0])
        conn.execute("UPDATE people SET is_public=1 WHERE id=?", (public_person,))

        password_hash = app_module.generate_password_hash("normal-public-viewer-password")
        for username, person_id in (
            ("normal-public-viewer", my_person),
            ("public-owner", public_person),
            ("private-owner", private_person),
        ):
            conn.execute(
                """
                INSERT INTO users(
                    username,password_hash,is_admin,role,is_superadmin,active,
                    person_id,manager_username
                ) VALUES(?,?,0,'user',0,1,?,'ci-admin')
                """,
                (username, password_hash, person_id),
            )
        conn.commit()
        conn.close()

        own_card_id = self.add_card(
            "My Private Card",
            owner="Me",
            location="My Secret Shelf",
        )
        public_card_id = self.add_card(
            "Public Friend Card",
            owner="Friend",
            location="Friend Secret Shelf",
            quantity=2,
        )
        private_card_id = self.add_card(
            "Private Stranger Card",
            owner="Private Stranger",
            location="Private Stranger Shelf",
        )

        viewer = app_module.app.test_client()
        viewer_csrf = "public-viewer-csrf-token-0123456789"
        with viewer.session_transaction() as session:
            session["username"] = "normal-public-viewer"
            session["csrf_token"] = viewer_csrf

        # Public collections stay hidden until the viewer opts in.
        private_view = viewer.get("/?view=list", base_url="http://localhost")
        self.assertEqual(private_view.status_code, 200)
        self.assertIn("My Private Card", private_view.get_data(as_text=True))
        self.assertNotIn("Public Friend Card", private_view.get_data(as_text=True))
        self.assertNotIn("Private Stranger Card", private_view.get_data(as_text=True))

        # Opting in adds public cards, but does not expose other private collections.
        public_view = viewer.get(
            "/?public=1&view=list",
            base_url="http://localhost",
        )
        self.assertEqual(public_view.status_code, 200, public_view.get_data(as_text=True))
        public_html = public_view.get_data(as_text=True)
        self.assertIn("My Private Card", public_html)
        self.assertIn("Public Friend Card", public_html)
        self.assertIn('href="/"', public_html)
        self.assertIn(">Inventory</a>", public_html)
        self.assertNotIn("Private Stranger Card", public_html)
        self.assertIn("Public", public_html)
        self.assertIn("Not shared", public_html)
        self.assertNotIn("Friend Secret Shelf", public_html)
        self.assertNotIn("Private Stranger Shelf", public_html)
        self.assertIn("My Secret Shelf", public_html)  # Own collection locations remain visible.

        # The public toggle remains additive even when the viewer selects one owner.
        selected_owner_view = viewer.get(
            "/?owner=Me&public=1&view=list",
            base_url="http://localhost",
        )
        self.assertEqual(selected_owner_view.status_code, 200)
        selected_owner_html = selected_owner_view.get_data(as_text=True)
        self.assertIn("My Private Card", selected_owner_html)
        self.assertIn("Public Friend Card", selected_owner_html)
        self.assertNotIn("Private Stranger Card", selected_owner_html)
        self.assertIn('name="public" value="1" checked', selected_owner_html)
        self.assertIn('value="Me" selected', selected_owner_html)

        # Selecting one public collection narrows the view to that collection.
        one_public_owner = viewer.get(
            "/?owner=Friend&public=1&view=list",
            base_url="http://localhost",
        )
        self.assertEqual(one_public_owner.status_code, 200)
        one_public_html = one_public_owner.get_data(as_text=True)
        self.assertIn("Public Friend Card", one_public_html)
        self.assertNotIn("My Private Card", one_public_html)
        self.assertNotIn("Private Stranger Card", one_public_html)

        # Private-data qualifiers and query filters cannot infer public storage metadata.
        private_qualifier_view = viewer.get(
            '/?q=loc:"Friend%20Secret%20Shelf"&public=1&view=list',
            base_url="http://localhost",
        )
        self.assertEqual(private_qualifier_view.status_code, 200)
        private_qualifier_html = private_qualifier_view.get_data(as_text=True)
        self.assertIn("Public Friend Card", private_qualifier_html)
        self.assertNotIn("Friend Secret Shelf", private_qualifier_html)
        self.assertIn("Location, deck, and vending filters are paused", private_qualifier_html)

        location_param_view = viewer.get(
            "/?location=Friend%20Secret%20Shelf&public=1&view=list",
            base_url="http://localhost",
        )
        self.assertEqual(location_param_view.status_code, 200)
        self.assertIn("Public Friend Card", location_param_view.get_data(as_text=True))

        # Public cards have no edit controls, and server-side writes are denied.
        public_row_start = public_html.index(f'id="row-{public_card_id}"')
        public_row_end = public_html.index("</tr>", public_row_start)
        public_row = public_html[public_row_start:public_row_end]
        self.assertNotIn("qty-input", public_row)
        self.assertNotIn("owner-input", public_row)
        self.assertNotIn("location-input", public_row)

        denied_update = viewer.post(
            "/update",
            json={"id": public_card_id, "field": "quantity", "value": 99},
            headers={"X-CSRFToken": viewer_csrf},
            base_url="http://localhost",
        )
        self.assertEqual(denied_update.status_code, 403)

        # Preferences let the signed-in owner change only their own collection.
        preferences = viewer.get("/preferences", base_url="http://localhost")
        self.assertEqual(preferences.status_code, 200)
        self.assertIn("Make my collection public", preferences.get_data(as_text=True))

        enabled = viewer.post(
            "/account/collection-visibility",
            data={
                "csrf_token": viewer_csrf,
                "is_public": "1",
                "person_id": str(private_person),  # ignored; only the session owner's collection is changed
            },
            base_url="http://localhost",
        )
        self.assertEqual(enabled.status_code, 302)
        conn = self.connect()
        visibility = {
            row["name"]: int(row["is_public"])
            for row in conn.execute(
                "SELECT name,is_public FROM people WHERE id IN (?,?,?)",
                (my_person, public_person, private_person),
            ).fetchall()
        }
        conn.close()
        self.assertEqual(visibility["Me"], 1)
        self.assertEqual(visibility["Friend"], 1)
        self.assertEqual(visibility["Private Stranger"], 0)

        # Unchecking the preference turns only the account owner's collection private again.
        disabled = viewer.post(
            "/account/collection-visibility",
            data={"csrf_token": viewer_csrf},
            base_url="http://localhost",
        )
        self.assertEqual(disabled.status_code, 302)
        conn = self.connect()
        own_visibility = conn.execute(
            "SELECT is_public FROM people WHERE id=?",
            (my_person,),
        ).fetchone()
        conn.close()
        self.assertEqual(int(own_visibility["is_public"]), 0)

    def test_regular_user_cannot_import_or_manually_add_to_another_collection(self) -> None:
        conn = self.connect()
        my_person = conn.execute("SELECT id FROM people WHERE name='Me'").fetchone()
        conn.execute(
            """INSERT INTO users(
                username,password_hash,is_admin,role,is_superadmin,active,
                person_id,manager_username
            ) VALUES(?,?,?,?,?,1,?,?)""",
            (
                "normal-importer",
                app_module.generate_password_hash("normal-user-password-456"),
                0, "user", 0, int(my_person["id"]), "ci-admin",
            ),
        )
        conn.commit()
        conn.close()

        user_client = app_module.app.test_client()
        with user_client.session_transaction() as session:
            session["username"] = "normal-importer"
            session["csrf_token"] = "normal-user-csrf-token-import"

        csv_response = user_client.post(
            "/import_csv",
            data={
                "csrf_token": "normal-user-csrf-token-import",
                "owner": "Friend",
                "file": (io.BytesIO(b"name,owner,quantity\\nForged Import,Friend,1\\n"), "cards.csv"),
            },
            content_type="multipart/form-data",
            base_url="http://localhost",
        )
        self.assertEqual(csv_response.status_code, 403)
        manual_response = user_client.post(
            "/admin/manual_add",
            data={
                "csrf_token": "normal-user-csrf-token-import",
                "name": "Forged Manual Add",
                "owner": "Friend",
                "quantity": "1",
            },
            base_url="http://localhost",
        )
        self.assertEqual(manual_response.status_code, 302)
        conn = self.connect()
        self.assertIsNone(conn.execute(
            "SELECT id FROM inventory WHERE name='Forged Manual Add'"
        ).fetchone())
        conn.close()

    def test_person_assignment_form_in_admin_has_csrf_token(self) -> None:
        conn = self.connect()
        conn.execute("INSERT INTO users(username,password_hash,is_admin,role,is_superadmin,active) VALUES(?,?,?,?,?,1)",
                     ("needs-person-link", app_module.generate_password_hash("user-password-long-enough"), 1, "admin", 0))
        conn.commit()
        conn.close()
        response = self.client.get("/admin", base_url="http://localhost")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        action = 'action="/admin/users/needs-person-link/person"'
        self.assertIn(action, page)
        form_start = page.index(action)
        form_end = page.index("</form>", form_start)
        self.assertIn('name="csrf_token"', page[form_start:form_end])
        create_action = 'action="/admin/users"'
        self.assertIn(create_action, page)
        create_start = page.index(create_action)
        create_end = page.index("</form>", create_start)
        self.assertIn('name="csrf_token"', page[create_start:create_end])

    def test_vending_page_uses_shared_selection_and_admin_bulk_controls(self) -> None:
        self.add_card("Selectable Vending Card", owner="Me", for_vending=1)
        response = self.client.get("/vending", base_url="http://localhost")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("multi-select.js", page)
        self.assertIn("vendorApplyBulkEdit", page)
        self.assertIn("vendor-select-checkbox", page)

    def test_legacy_user_schema_migrates_person_assignment_column_without_losing_accounts(self) -> None:
        legacy_db = self.root / "legacy-users.db"
        with sqlite3.connect(legacy_db) as conn:
            conn.execute("""CREATE TABLE users (
                username TEXT PRIMARY KEY COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            conn.execute(
                "INSERT INTO users(username,password_hash,is_admin) VALUES(?,?,?)",
                ("legacy-admin", "already-hashed-password", 1),
            )
        original_db = app_module.DB_INV
        original_auth = app_module._AUTH_READY
        try:
            app_module.DB_INV = legacy_db
            app_module._AUTH_READY = False
            app_module.migrate_db()
            with sqlite3.connect(legacy_db) as conn:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
                self.assertIn("person_id", columns)
                row = conn.execute("SELECT username,password_hash,person_id FROM users WHERE username='legacy-admin'").fetchone()
                self.assertEqual(row[:2], ("legacy-admin", "already-hashed-password"))
                self.assertIsNotNone(row[2], "legacy accounts receive a dedicated collection during migration")
        finally:
            app_module.DB_INV = original_db
            app_module._AUTH_READY = original_auth

    def test_inventory_uses_shared_multi_select_script_and_safe_modes(self) -> None:
        self.add_card("UI mode test card")
        response = self.client.get("/?view=grid", base_url="http://localhost")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn('data-inventory-mode="browse"', page)
        self.assertIn('data-mode="select"', page)
        self.assertIn('data-mode="edit"', page)
        self.assertIn('multi-select.js', page)
        self.assertIn('edit-only-control', page)

    def test_deck_and_role_tags_migrate_on_existing_schema(self) -> None:
        legacy_db = self.root / "legacy-deck-schema.db"
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(legacy_db) as conn:
            conn.execute("CREATE TABLE decklists (id INTEGER PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'manual', source_url TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
            conn.execute("CREATE TABLE deck_cards (id INTEGER PRIMARY KEY, deck_id INTEGER NOT NULL, name TEXT NOT NULL, quantity INTEGER NOT NULL DEFAULT 1, scryfall_id TEXT, set_code TEXT, collector_number TEXT, category TEXT, finish TEXT DEFAULT 'normal', tcgplayer_id TEXT)")
            conn.execute("INSERT INTO decklists(id,name,source,created_at,updated_at) VALUES(1,'Old deck','manual',?,?)", (now, now))
            conn.execute("INSERT INTO deck_cards(id,deck_id,name,quantity) VALUES(1,1,'Sol Ring',1)")
        original_db, original_auth = app_module.DB_INV, app_module._AUTH_READY
        try:
            app_module.DB_INV = legacy_db
            app_module._AUTH_READY = False
            app_module.migrate_db()
            with sqlite3.connect(legacy_db) as conn:
                deck_columns = {row[1] for row in conn.execute("PRAGMA table_info(decklists)")}
                card_columns = {row[1] for row in conn.execute("PRAGMA table_info(deck_cards)")}
                self.assertTrue({"tags_json", "person_name", "cover_filename", "cover_scryfall_id"}.issubset(deck_columns))
                self.assertIn("role_tags_json", card_columns)
                self.assertEqual(conn.execute("SELECT tags_json FROM decklists WHERE id=1").fetchone()[0], "[]")
                self.assertEqual(conn.execute("SELECT role_tags_json FROM deck_cards WHERE id=1").fetchone()[0], "[]")
        finally:
            app_module.DB_INV, app_module._AUTH_READY = original_db, original_auth

    def test_archidekt_import_normalizes_deck_tags_and_card_categories(self) -> None:
        payload = {
            "name": "Tagged Archidekt Deck",
            "tags": [{"name": "Budget"}, {"name": "Upgrading"}],
            "categories": [{"name": "Ramp", "includedInDeck": True}],
            "cards": [{"quantity": 1, "categories": ["Ramp", "Card Draw"],
                       "card": {"name": "Sol Ring", "displayName": "Sol Ring", "edition": {"editionCode": "cmm", "collectorNumber": "123"}}}],
        }
        cards = app_module.normalize_archidekt_cards(payload)
        self.assertEqual(app_module._deck_tags_from_payload(payload), ["Budget", "Upgrading"])
        self.assertEqual(cards[0]["name"], "Sol Ring")
        self.assertEqual(set(cards[0]["role_tags"]), {"Ramp", "Card Draw"})

    def test_moxfield_payload_preserves_deck_and_card_tags(self) -> None:
        payload = {
            "name": "Moxfield Tagged Deck",
            "tags": ["Aristocrats", "Upgrading"],
            "mainboard": {
                "abc": {"quantity": 1, "card": {"name": "Blood Artist", "set": "2x2", "cn": "73"}, "tags": ["Combo", "Drain"]},
            },
        }
        cards, deck_tags = app_module.normalize_moxfield_deck(payload)
        self.assertEqual(deck_tags, ["Aristocrats", "Upgrading"])
        self.assertEqual(cards[0]["name"], "Blood Artist")
        self.assertEqual(cards[0]["set_code"], "2X2")
        self.assertEqual(set(cards[0]["role_tags"]), {"Combo", "Drain"})

    def test_moxfield_style_text_sections_preserve_role_tags(self) -> None:
        cards = app_module.parse_text_decklist("#Ramp\n1 Sol Ring\n#Card Draw\n1 Phyrexian Arena")
        self.assertEqual(cards[0]["role_tags"], ["Ramp"])
        self.assertEqual(cards[1]["role_tags"], ["Card Draw"])

    def test_deck_csv_import_preserves_card_and_deck_tags(self) -> None:
        csv_text = "Name,Quantity,Board,Tags,Deck Tags,Set,Collector Number\nSol Ring,1,Mainboard,\"Ramp; Artifact\",\"Budget, Upgrading\",cmm,123\n"
        cards, deck_tags = app_module.parse_deck_csv(csv_text)
        self.assertEqual(cards[0]["role_tags"], ["Ramp", "Artifact"])
        self.assertEqual(deck_tags, ["Budget", "Upgrading"])
        self.assertEqual(cards[0]["set_code"], "CMM")

    def test_deck_settings_save_person_and_deck_tags(self) -> None:
        deck_id = self.add_deck("Settings test deck")
        response = self.client.post(
            f"/decks/{deck_id}/settings",
            data={"csrf_token": self.csrf, "name": "Updated deck", "person_name": "Friend", "deck_tags": "Budget, Upgrading, Budget"},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        row = conn.execute("SELECT name,person_name,tags_json FROM decklists WHERE id=?", (deck_id,)).fetchone()
        conn.close()
        self.assertEqual(row["name"], "Updated deck")
        self.assertEqual(row["person_name"], "Friend")
        self.assertEqual(json.loads(row["tags_json"]), ["Budget", "Upgrading"])

    def test_deck_card_role_tags_can_be_added_and_edited(self) -> None:
        deck_id = self.add_deck("Role tags deck")
        conn = self.connect()
        cur = conn.execute("INSERT INTO deck_cards(deck_id,name,quantity,category,finish,role_tags_json) VALUES(?,?,?,?,?,?)", (deck_id,"Sol Ring",1,"Mainboard","normal","[]"))
        card_id = cur.lastrowid
        conn.commit(); conn.close()
        response = self.client.post(
            f"/decks/{deck_id}/cards/{card_id}/edit",
            data={"csrf_token": self.csrf, "name": "Sol Ring", "quantity": "1", "category": "Mainboard", "role_tags": "Ramp, Artifact", "finish": "normal"},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        row = conn.execute("SELECT role_tags_json FROM deck_cards WHERE id=?", (card_id,)).fetchone()
        conn.close()
        self.assertEqual(json.loads(row["role_tags_json"]), ["Ramp", "Artifact"])

    def test_deck_cover_upload_is_validated_and_served_from_persistent_data_dir(self) -> None:
        deck_id = self.add_deck("Cover deck")
        original_data_dir = app_module.DATA_DIR
        app_module.DATA_DIR = self.root / "cover-data"
        try:
            response = self.client.post(
                f"/decks/{deck_id}/cover",
                data={"csrf_token": self.csrf, "cover_mode": "upload", "cover_image": (io.BytesIO(b"\xff\xd8\xff" + b"jpeg-test-content"), "cover.jpg")},
                content_type="multipart/form-data",
                base_url="http://localhost",
            )
            self.assertEqual(response.status_code, 302)
            conn = self.connect()
            # DB_INV was assigned to a separate test path, so use the application's test DB.
            row = conn.execute("SELECT cover_filename FROM decklists WHERE id=?", (deck_id,)).fetchone()
            conn.close()
            self.assertTrue(row["cover_filename"].endswith(".jpg"))
            cover_path = app_module.DATA_DIR / "deck_covers" / row["cover_filename"]
            self.assertTrue(cover_path.exists())
            cover_response = self.client.get(f"/deck-covers/{row['cover_filename']}", base_url="http://localhost")
            self.assertEqual(cover_response.status_code, 200)
            self.assertEqual(cover_response.data, b"\xff\xd8\xff" + b"jpeg-test-content")
        finally:
            app_module.DATA_DIR = original_data_dir

    def test_deck_dashboard_renders_tags_and_filters_by_tag(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        conn = self.connect()
        conn.execute("INSERT INTO decklists(name,source,created_at,updated_at,tags_json,person_name) VALUES(?,?,?,?,?,?)", ("Budget Commander", "manual", now, now, json.dumps(["Budget", "Commander"]), "Friend"))
        conn.execute("INSERT INTO decklists(name,source,created_at,updated_at,tags_json,person_name) VALUES(?,?,?,?,?,?)", ("Upgrading Deck", "manual", now, now, json.dumps(["Upgrading"]), "Me"))
        conn.commit(); conn.close()
        response = self.client.get("/decks?tag=Budget", base_url="http://localhost")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("Budget Commander", page)
        self.assertNotIn("Upgrading Deck", page)
        self.assertIn("deck-dashboard-grid", page)

    def test_deck_import_route_persists_moxfield_tags(self) -> None:
        payload = {
            "name": "Imported Moxfield Tags",
            "tags": ["Combo", "Budget"],
            "mainboard": {"c1": {"quantity": 1, "card": {"name": "Sol Ring"}, "tags": ["Ramp"]}},
        }
        with patch.object(app_module, "fetch_moxfield_deck", return_value=payload):
            response = self.client.post(
                "/decks/import",
                data={"csrf_token": self.csrf, "source_url": "https://www.moxfield.com/decks/AbCd1234", "deck_person": "Friend"},
                base_url="http://localhost",
            )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        deck = conn.execute("SELECT id,tags_json,person_name FROM decklists WHERE name='Imported Moxfield Tags'").fetchone()
        card = conn.execute("SELECT role_tags_json FROM deck_cards WHERE deck_id=?", (deck["id"],)).fetchone()
        conn.close()
        self.assertEqual(json.loads(deck["tags_json"]), ["Combo", "Budget"])
        self.assertEqual(deck["person_name"], "Friend")
        self.assertEqual(json.loads(card["role_tags_json"]), ["Ramp"])

    def test_deck_cover_rejects_svg_upload(self) -> None:
        deck_id = self.add_deck("Reject unsafe cover")
        original_data_dir = app_module.DATA_DIR
        app_module.DATA_DIR = self.root / "cover-data-svg"
        try:
            response = self.client.post(
                f"/decks/{deck_id}/cover",
                data={"csrf_token": self.csrf, "cover_mode": "upload", "cover_image": (io.BytesIO(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"), "cover.svg")},
                content_type="multipart/form-data",
                base_url="http://localhost",
            )
            self.assertEqual(response.status_code, 302)
            conn = self.connect()
            row = conn.execute("SELECT cover_filename,cover_scryfall_id FROM decklists WHERE id=?", (deck_id,)).fetchone()
            conn.close()
            self.assertIsNone(row["cover_filename"])
            self.assertIsNone(row["cover_scryfall_id"])
            self.assertFalse((app_module.DATA_DIR / "deck_covers").exists())
        finally:
            app_module.DATA_DIR = original_data_dir

    def test_deck_cover_can_only_use_a_card_in_that_deck(self) -> None:
        target_deck = self.add_deck("Cover target")
        other_deck = self.add_deck("Other deck")
        conn = self.connect()
        conn.execute("INSERT INTO deck_cards(deck_id,name,quantity,scryfall_id) VALUES(?,?,?,?)", (other_deck, "Other card", 1, "sid-card-not-in-target"))
        conn.commit(); conn.close()
        response = self.client.post(
            f"/decks/{target_deck}/cover",
            data={"csrf_token": self.csrf, "cover_mode": "card", "cover_scryfall_id": "sid-card-not-in-target"},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        row = conn.execute("SELECT cover_scryfall_id FROM decklists WHERE id=?", (target_deck,)).fetchone()
        conn.close()
        self.assertIsNone(row["cover_scryfall_id"])


    def test_set_counts_can_convert_only_normal_row_to_foil_without_losing_card(self) -> None:
        sid = "sid-halo-fountain-miku"
        original_id = self.add_card(
            "Halo Fountain", owner="Jonathan", location="Miku Binder", set_code="slx",
            collector_number="123", scryfall_id=sid, finish="normal", quantity=1, for_vending=0,
        )
        response = self.post_json(
            "/admin/set_counts",
            {"scryfall_id": sid, "owner": "Jonathan", "normal": 0, "foil": 1},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertTrue(response.get_json()["success"])

        conn = self.connect()
        rows = conn.execute(
            "SELECT id,name,set_code,collector_number,owner,quantity,finish,price,location,deck_id,for_vending "
            "FROM inventory WHERE scryfall_id=? AND owner=? ORDER BY finish",
            (sid, "Jonathan"),
        ).fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertNotEqual(row["id"], original_id)
        self.assertEqual(row["name"], "Halo Fountain")
        self.assertEqual(row["set_code"], "slx")
        self.assertEqual(row["collector_number"], "123")
        self.assertEqual(row["quantity"], 1)
        self.assertEqual(row["finish"], "foil")
        self.assertEqual(row["price"], "1.00")
        self.assertEqual(row["location"], "Miku Binder")
        self.assertEqual(row["deck_id"], None)
        self.assertEqual(row["for_vending"], 0)

    def test_editing_finish_to_etched_preserves_exact_finish(self) -> None:
        item_id = self.add_card(
            "Etched Finish Card",
            scryfall_id="sid-etched-finish-edit",
            finish="foil",
            quantity=1,
            owner="Jonathan",
            location="Binder A",
        )
        response = self.post_json(
            "/update",
            {"id": item_id, "field": "finish", "value": "etched"},
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        conn = self.connect()
        row = conn.execute("SELECT finish FROM inventory WHERE id=?", (item_id,)).fetchone()
        conn.close()
        self.assertEqual(row["finish"], "etched")

    def test_editing_finish_merges_same_printing_into_existing_stack(self) -> None:
        scryfall_id = "sid-finish-edit-merge"
        normal_id = self.add_card(
            "Finish Edit Merge Card",
            scryfall_id=scryfall_id,
            finish="normal",
            quantity=4,
            owner="Jonathan",
            location="Binder A",
        )
        foil_id = self.add_card(
            "Finish Edit Merge Card",
            scryfall_id=scryfall_id,
            finish="foil",
            quantity=2,
            owner="Jonathan",
            location="Binder A",
        )

        response = self.post_json(
            "/update",
            {"id": foil_id, "field": "finish", "value": "normal"},
        )

        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        conn = self.connect()
        rows = conn.execute(
            "SELECT id, quantity, finish FROM inventory WHERE scryfall_id=? ORDER BY id",
            (scryfall_id,),
        ).fetchall()
        conn.close()
        self.assertEqual(
            [(row["id"], row["quantity"], row["finish"]) for row in rows],
            [(normal_id, 6, "normal")],
        )

    def test_editing_finish_does_not_merge_different_vending_buckets(self) -> None:
        scryfall_id = "sid-finish-edit-vending-bucket"
        normal_id = self.add_card(
            "Vending Bucket Card",
            scryfall_id=scryfall_id,
            finish="normal",
            quantity=3,
            owner="Jonathan",
            location="Binder A",
            for_vending=0,
        )
        foil_id = self.add_card(
            "Vending Bucket Card",
            scryfall_id=scryfall_id,
            finish="foil",
            quantity=2,
            owner="Jonathan",
            location="Binder A",
            for_vending=1,
        )

        response = self.post_json(
            "/update",
            {"id": foil_id, "field": "finish", "value": "normal"},
        )

        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        conn = self.connect()
        rows = conn.execute(
            "SELECT id, quantity, finish, for_vending FROM inventory WHERE scryfall_id=? ORDER BY id",
            (scryfall_id,),
        ).fetchall()
        conn.close()
        self.assertEqual(
            [(row["id"], row["quantity"], row["finish"], row["for_vending"]) for row in rows],
            [(normal_id, 3, "normal", 0), (foil_id, 2, "normal", 1)],
        )

    def test_set_counts_rejects_unknown_card_without_mutating_inventory(self) -> None:
        response = self.post_json(
            "/admin/set_counts",
            {"scryfall_id": "missing-scryfall-id", "owner": "Jonathan", "normal": 0, "foil": 1},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(response.get_json()["success"])
        conn = self.connect()
        count = conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0]
        conn.close()
        self.assertEqual(count, 0)

if __name__ == "__main__":
    unittest.main()
