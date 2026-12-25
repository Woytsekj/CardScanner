"""Regression tests for deck ownership, inventory allocation, import finishes, and fuzzy identity."""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

_IMPORT_DATA_DIR = tempfile.mkdtemp(prefix="cardscanner-deck-redesign-import-")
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


class DeckImportFinishTests(unittest.TestCase):
    def test_archidekt_keeps_normal_and_foil_rows_separate(self) -> None:
        payload = {"cards": [
            {"quantity": 1, "isFoil": False, "card": {"name": "Psychosis Crawler", "uid": "11111111-1111-4111-8111-111111111111", "edition": {"editionCode": "MOC", "collectorNumber": "123"}}},
            {"quantity": 2, "isFoil": True, "card": {"name": "Psychosis Crawler", "uid": "11111111-1111-4111-8111-111111111111", "edition": {"editionCode": "MOC", "collectorNumber": "123"}}},
        ]}
        cards = app_module.normalize_archidekt_cards(payload)
        self.assertEqual([(c["finish"], c["quantity"]) for c in cards], [("normal", 1), ("foil", 2)])

    def test_archidekt_foil_modifier_is_recognized(self) -> None:
        payload = {"cards": [
            {"quantity": 1, "modifiers": ["Foil"], "card": {"name": "Sol Ring"}},
            {"quantity": 1, "modifiers": ["Full Art"], "card": {"name": "Sol Ring"}},
        ]}
        cards = app_module.normalize_archidekt_cards(payload)
        self.assertEqual(sorted((c["finish"], c["quantity"]) for c in cards), [("foil", 1), ("normal", 1)])

    def test_moxfield_string_false_is_not_treated_as_foil(self) -> None:
        payload = {"mainboard": {
            "normal": {"quantity": 1, "isFoil": "false", "card": {"name": "Sol Ring", "scryfall_id": "11111111-1111-4111-8111-111111111111", "set": "CMM", "cn": "390"}},
            "foil": {"quantity": 2, "isFoil": "true", "card": {"name": "Sol Ring", "scryfall_id": "11111111-1111-4111-8111-111111111111", "set": "CMM", "cn": "390"}},
        }}
        cards, _ = app_module.normalize_moxfield_deck(payload)
        self.assertEqual([(c["finish"], c["quantity"]) for c in cards], [("normal", 1), ("foil", 2)])

    def test_csv_explicit_false_overrides_finish_column(self) -> None:
        cards, _ = app_module.parse_deck_csv("Name,Quantity,Finish,Foil\nSol Ring,1,Foil,false\n")
        self.assertEqual(cards[0]["finish"], "normal")


class DeckRedesignDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cardscanner-deck-redesign-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        app_module.DB_INV = root / "inventory.db"
        app_module.DB_ART = root / "art.db"
        app_module.PRICES_FILE = root / "prices.json"
        app_module.PRICE_META_FILE = root / "price-meta.json"
        app_module._PRICE_CACHE = {"key": None, "prices": {}}
        app_module._AUTH_READY = False
        app_module.migrate_db()
        self.client = app_module.app.test_client()
        self.csrf = "unit-test-csrf-token-012345678901234567890"
        with self.client.session_transaction() as session:
            session["username"] = "ci-admin"
            session["csrf_token"] = self.csrf
            session["is_admin"] = True

    def connect(self):
        return app_module.connect_inventory()

    def add_deck(self, name: str, owner: str = "Jonathan") -> int:
        now = datetime.now(timezone.utc).isoformat()
        conn = self.connect()
        cur = conn.execute(
            "INSERT INTO decklists(name,source,created_at,updated_at,person_name) VALUES(?,?,?,?,?)",
            (name, "manual", now, now, owner),
        )
        deck_id = int(cur.lastrowid)
        conn.commit()
        conn.close()
        return deck_id

    def add_requirement(self, deck_id: int, name: str = "Psychosis Crawler", quantity: int = 4, sid: str = "deck-printing") -> int:
        conn = self.connect()
        cur = conn.execute(
            "INSERT INTO deck_cards(deck_id,name,quantity,scryfall_id,set_code,collector_number,category,finish) VALUES(?,?,?,?,?,?,?,?)",
            (deck_id, name, quantity, sid, "MOC", "123", "Mainboard", "normal"),
        )
        card_id = int(cur.lastrowid)
        conn.commit()
        conn.close()
        return card_id

    def add_inventory(self, owner: str, *, name: str = "Psychosis Crawler", sid: str = "deck-printing", deck_id: int | None = None, quantity: int = 1, finish: str = "normal") -> int:
        conn = self.connect()
        cur = conn.execute(
            """INSERT INTO inventory(scryfall_id,name,set_code,rarity,price,owner,quantity,finish,
               collector_number,location,deck_id,for_vending) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)""",
            (sid, name, "MOC", "Mythic", "5.00", owner, quantity, finish, "123", "Binder A", deck_id),
        )
        item_id = int(cur.lastrowid)
        conn.commit()
        conn.close()
        return item_id

    def test_source_results_are_complete_and_priority_ordered(self) -> None:
        current = self.add_deck("Current deck")
        other = self.add_deck("Older deck")
        self.add_requirement(current)
        self.add_inventory("Jonathan", deck_id=current)
        self.add_inventory("Jonathan", deck_id=None)
        self.add_inventory("Jonathan", deck_id=other)
        self.add_inventory("Friend", deck_id=None)

        comparison, stats = app_module.deck_comparison(current, "ignored")
        item = comparison[0]
        self.assertEqual([s["status"] for s in item["sources"]], ["current", "free", "other-deck", "other-owner"])
        self.assertEqual(item["missing"], 0, "blue and purple inventory copies must not be mislabeled as nobody-owns-it BUY rows")
        self.assertEqual(item["other_deck_available"], 1)
        self.assertEqual(item["other_people_available"], 1)
        self.assertEqual(stats["owned"], 3, "Jonathan's blue copy counts as owned; the purple copy does not")

    def test_fuzzy_matching_falls_back_to_name_when_inventory_metadata_is_missing(self) -> None:
        current = self.add_deck("Crawler deck")
        self.add_requirement(current, sid="11111111-1111-4111-8111-111111111111")
        self.add_inventory("Jonathan", sid="22222222-2222-4222-8222-222222222222", quantity=1)
        comparison, _ = app_module.deck_comparison(current, "Jonathan", fuzzy=True)
        self.assertEqual(comparison[0]["free_available"], 1)
        self.assertEqual(comparison[0]["missing"], 3)

    def test_moving_blue_copy_keeps_previous_deck_requirement_and_marks_it_blue(self) -> None:
        previous = self.add_deck("Previous deck")
        current = self.add_deck("Current deck")
        self.add_requirement(previous, quantity=1)
        self.add_requirement(current, quantity=1)
        inventory_id = self.add_inventory("Jonathan", deck_id=previous, quantity=1)

        response = self.client.post(
            f"/decks/{current}/move-inventory",
            data={"csrf_token": self.csrf, "inventory_id": str(inventory_id), "quantity": "1"},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        inventory_row = conn.execute("SELECT deck_id,owner,location FROM inventory WHERE id=?", (inventory_id,)).fetchone()
        previous_requirement = conn.execute("SELECT COUNT(*) FROM deck_cards WHERE deck_id=?", (previous,)).fetchone()[0]
        conn.close()
        self.assertEqual(inventory_row["deck_id"], current)
        self.assertEqual(inventory_row["owner"], "Jonathan")
        self.assertEqual(inventory_row["location"], "Binder A")
        self.assertEqual(previous_requirement, 1, "moving a physical copy must not delete the old deck's requested card")

        old_comparison, _ = app_module.deck_comparison(previous, "Jonathan")
        self.assertEqual(old_comparison[0]["sources"][0]["status"], "other-deck")

    def test_inventory_to_deck_supports_ajax_json_without_redirect(self) -> None:
        deck_id = self.add_deck("AJAX allocation")
        requirement_id = self.add_requirement(deck_id)
        inventory_id = self.add_inventory("Jonathan", quantity=2)

        response = self.client.post(
            f"/decks/{deck_id}/move-inventory",
            data={
                "csrf_token": self.csrf,
                "inventory_id": str(inventory_id),
                "deck_card_id": str(requirement_id),
                "quantity": "1",
            },
            headers={
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest",
            },
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["success"], payload)
        self.assertIn("Moved 1", payload["message"])

        conn = self.connect()
        rows = conn.execute(
            "SELECT deck_id,quantity FROM inventory WHERE owner='Jonathan' AND scryfall_id='deck-printing' ORDER BY id"
        ).fetchall()
        conn.close()
        self.assertEqual(sum(int(row["quantity"]) for row in rows), 2)
        self.assertEqual(sum(int(row["quantity"]) for row in rows if row["deck_id"] == deck_id), 1)
        self.assertEqual(sum(int(row["quantity"]) for row in rows if row["deck_id"] is None), 1)

    def test_ajax_assignment_targets_the_selected_duplicate_deck_requirement(self) -> None:
        deck_id = self.add_deck("Selected duplicate requirement")
        first_id = self.add_requirement(
            deck_id, name="Psychosis Crawler", quantity=1, sid="first-placeholder"
        )
        second_id = self.add_requirement(
            deck_id, name="Psychosis Crawler", quantity=1, sid="second-placeholder"
        )
        inventory_id = self.add_inventory(
            "Jonathan", name="Psychosis Crawler", sid="owned-alt-printing", quantity=1
        )

        response = self.client.post(
            f"/decks/{deck_id}/move-inventory",
            data={
                "csrf_token": self.csrf,
                "inventory_id": str(inventory_id),
                "deck_card_id": str(second_id),
                "quantity": "1",
                "fuzzy": "1",
            },
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertTrue(response.get_json()["success"])

        conn = self.connect()
        rows = {
            int(row["id"]): row["scryfall_id"]
            for row in conn.execute(
                "SELECT id,scryfall_id FROM deck_cards WHERE deck_id=?",
                (deck_id,),
            ).fetchall()
        }
        conn.close()
        self.assertEqual(rows[first_id], "first-placeholder")
        self.assertEqual(rows[second_id], "owned-alt-printing")

    def test_deck_dashboard_shows_allocated_inventory_copy_count(self) -> None:
        deck_id = self.add_deck("Inventory count dashboard")
        self.add_requirement(deck_id)
        self.add_inventory("Jonathan", deck_id=deck_id, quantity=3)

        response = self.client.get("/decks", base_url="http://localhost")
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-allocated-copies="3"', response.get_data(as_text=True))

    def test_deck_view_exposes_inventory_assignment_in_sidebar_not_bottom_table(self) -> None:
        deck_id = self.add_deck("Sidebar allocation")
        self.add_requirement(deck_id)
        self.add_inventory("Jonathan", quantity=1)

        response = self.client.get(f"/decks/{deck_id}", base_url="http://localhost")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('id="deckInspectorInventoryPanel"', html)
        self.assertIn('id="deckInspectorMoveStatus"', html)
        self.assertIn("Inventory &amp; deck assignment", html)
        self.assertNotIn("Inventory matching and allocation details", html)
        self.assertNotIn('class="deck-allocation-details"', html)

    def test_deleting_deck_defaults_to_returning_allocated_inventory_to_free_pool(self) -> None:
        deck_id = self.add_deck("Delete deck preserve inventory")
        card_id = self.add_requirement(
            deck_id, name="Preserved Card", quantity=2, sid="preserved-printing"
        )
        inventory_id = self.add_inventory(
            "Jonathan", name="Preserved Card", sid="preserved-printing",
            deck_id=deck_id, quantity=3,
        )

        response = self.client.post(
            f"/decks/{deck_id}/delete",
            data={"csrf_token": self.csrf},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)

        conn = self.connect()
        deck_exists = conn.execute(
            "SELECT COUNT(*) FROM decklists WHERE id=?", (deck_id,)
        ).fetchone()[0]
        card_exists = conn.execute(
            "SELECT COUNT(*) FROM deck_cards WHERE id=?", (card_id,)
        ).fetchone()[0]
        inventory = conn.execute(
            "SELECT deck_id,quantity,owner,location FROM inventory WHERE id=?",
            (inventory_id,),
        ).fetchone()
        conn.close()

        self.assertEqual(deck_exists, 0)
        self.assertEqual(card_exists, 0)
        self.assertIsNone(inventory["deck_id"])
        self.assertEqual(inventory["quantity"], 3)
        self.assertEqual(inventory["owner"], "Jonathan")
        self.assertEqual(inventory["location"], "Binder A")

    def test_deleting_deck_can_permanently_remove_only_its_allocated_inventory(self) -> None:
        deck_id = self.add_deck("Delete wrong imported deck")
        other_deck_id = self.add_deck("Keep other deck")
        self.add_requirement(
            deck_id, name="Wrong Import Card", quantity=2, sid="wrong-import-printing"
        )
        assigned_id = self.add_inventory(
            "Jonathan", name="Wrong Import Card", sid="wrong-import-printing",
            deck_id=deck_id, quantity=2,
        )
        free_id = self.add_inventory(
            "Jonathan", name="Wrong Import Card", sid="wrong-import-printing",
            deck_id=None, quantity=4,
        )
        other_deck_inventory_id = self.add_inventory(
            "Jonathan", name="Wrong Import Card", sid="wrong-import-printing",
            deck_id=other_deck_id, quantity=1,
        )

        response = self.client.post(
            f"/decks/{deck_id}/delete",
            data={"csrf_token": self.csrf, "delete_inventory": "1"},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)

        conn = self.connect()
        deck_exists = conn.execute(
            "SELECT COUNT(*) FROM decklists WHERE id=?", (deck_id,)
        ).fetchone()[0]
        assigned_exists = conn.execute(
            "SELECT COUNT(*) FROM inventory WHERE id=?", (assigned_id,)
        ).fetchone()[0]
        free = conn.execute(
            "SELECT deck_id,quantity FROM inventory WHERE id=?", (free_id,)
        ).fetchone()
        other_deck_inventory = conn.execute(
            "SELECT deck_id,quantity FROM inventory WHERE id=?",
            (other_deck_inventory_id,),
        ).fetchone()
        conn.close()

        self.assertEqual(deck_exists, 0)
        self.assertEqual(assigned_exists, 0)
        self.assertIsNone(free["deck_id"])
        self.assertEqual(free["quantity"], 4)
        self.assertEqual(other_deck_inventory["deck_id"], other_deck_id)
        self.assertEqual(other_deck_inventory["quantity"], 1)

    def test_removing_deck_card_returns_its_assigned_copies_to_free_pool(self) -> None:
        deck_id = self.add_deck("Remove card returns copies")
        card_id = self.add_requirement(
            deck_id, name="Returned Pool Card", quantity=1, sid="returned-pool-printing"
        )
        assigned_id = self.add_inventory(
            "Jonathan", name="Returned Pool Card", sid="returned-pool-printing",
            deck_id=deck_id, quantity=2,
        )
        foil_id = self.add_inventory(
            "Jonathan", name="Returned Pool Card", sid="returned-pool-printing",
            deck_id=deck_id, quantity=1, finish="foil",
        )
        unrelated_id = self.add_inventory(
            "Jonathan", name="Different Assigned Card", sid="different-assigned-printing",
            deck_id=deck_id, quantity=3,
        )

        response = self.client.post(
            f"/decks/{deck_id}/cards/{card_id}/delete",
            data={"csrf_token": self.csrf},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)

        conn = self.connect()
        rows = {
            int(row["id"]): dict(row)
            for row in conn.execute(
                "SELECT id,deck_id,quantity,owner,location,finish FROM inventory WHERE id IN (?,?,?)",
                (assigned_id, foil_id, unrelated_id),
            ).fetchall()
        }
        remaining_requirements = conn.execute(
            "SELECT COUNT(*) FROM deck_cards WHERE id=? AND deck_id=?",
            (card_id, deck_id),
        ).fetchone()[0]
        conn.close()

        self.assertIsNone(rows[assigned_id]["deck_id"])
        self.assertEqual(rows[assigned_id]["quantity"], 2)
        self.assertEqual(rows[assigned_id]["owner"], "Jonathan")
        self.assertEqual(rows[assigned_id]["location"], "Binder A")
        self.assertEqual(rows[foil_id]["deck_id"], deck_id, "A different finish must not be released.")
        self.assertEqual(rows[unrelated_id]["deck_id"], deck_id, "Unrelated deck cards must stay assigned.")
        self.assertEqual(remaining_requirements, 0)

    def test_inventory_csv_import_foil_flag_overrides_finish_column(self) -> None:
        csv_data = (
            "Name,Set code,Collector number,Foil,Finish,Quantity\n"
            "Foil Test Card,MOC,123,true,normal,1\n"
            "Nonfoil Test Card,MOC,124,false,foil,1\n"
        )
        response = self.client.post(
            "/import_csv",
            data={"csrf_token": self.csrf, "file": (io.BytesIO(csv_data.encode()), "manabox.csv")},
            content_type="multipart/form-data",
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        conn = self.connect()
        rows = conn.execute(
            "SELECT name,finish FROM inventory WHERE name IN ('Foil Test Card','Nonfoil Test Card') ORDER BY name"
        ).fetchall()
        conn.close()
        self.assertEqual([(row["name"], row["finish"]) for row in rows],
                         [("Foil Test Card", "foil"), ("Nonfoil Test Card", "normal")])

    def test_basic_land_requirement_matches_any_art_without_global_fuzzy_mode(self) -> None:
        deck_id = self.add_deck("Basic land deck")
        conn = self.connect()
        conn.execute(
            """INSERT INTO deck_cards(deck_id,name,quantity,scryfall_id,set_code,collector_number,category,finish,any_printing)
               VALUES(?,?,?,?,?,?,?,?,1)""",
            (deck_id, "Island", 3, "archidekt-placeholder-art", "M21", "265", "Mainboard", "normal"),
        )
        conn.commit()
        conn.close()
        self.add_inventory("Jonathan", name="Island", sid="binder-island-art", quantity=3)

        comparison, _ = app_module.deck_comparison(deck_id, "Jonathan", fuzzy=False)
        self.assertTrue(comparison[0]["any_printing"])
        self.assertEqual(comparison[0]["free_available"], 3)
        self.assertEqual(comparison[0]["missing"], 0)
        mismatched_land = {"name": "Snow-Covered Island", "scryfall_id": "snow-island", "finish": "normal", "oracle_id": "shared-oracle-test"}
        generic_island = {"name": "Island", "scryfall_id": "island-placeholder", "finish": "normal", "any_printing": 1, "card_oracle_id": "shared-oracle-test"}
        self.assertFalse(app_module._deck_inventory_matches(generic_island, mismatched_land, fuzzy=True))
        foil_island = dict(mismatched_land, name="Island", finish="foil")
        self.assertFalse(app_module._deck_inventory_matches(generic_island, foil_island, fuzzy=True))

    def test_imported_basic_lands_are_saved_as_generic_printing_requirements(self) -> None:
        deck_id = app_module.save_deck(
            "Archidekt Basics", "archidekt-json", None,
            [{"name": "Island", "quantity": 8, "scryfall_id": "placeholder-island-art",
              "set_code": "M21", "collector_number": "265", "category": "Mainboard", "finish": "normal"}],
            person_name="Jonathan",
        )
        conn = self.connect()
        row = conn.execute("SELECT any_printing FROM deck_cards WHERE deck_id=?", (deck_id,)).fetchone()
        conn.close()
        self.assertEqual(row[0], 1)

    def test_existing_basic_land_entries_are_backfilled_once(self) -> None:
        deck_id = self.add_deck("Legacy basics")
        conn = self.connect()
        cur = conn.execute(
            "INSERT INTO deck_cards(deck_id,name,quantity,finish,any_printing) VALUES(?,?,?,?,0)",
            (deck_id, "Snow-Covered Forest", 4, "normal"),
        )
        card_id = int(cur.lastrowid)
        conn.execute("DELETE FROM app_migrations WHERE name='deck_basic_lands_any_printing_v1'")
        conn.commit()
        conn.close()

        app_module.migrate_db()
        conn = self.connect()
        row = conn.execute("SELECT any_printing FROM deck_cards WHERE id=?", (card_id,)).fetchone()
        conn.close()
        self.assertEqual(row[0], 1)

    def test_basic_land_name_detection_covers_snow_basics_and_wastes(self) -> None:
        for name in ("Plains", "Island", "Swamp", "Mountain", "Forest", "Wastes",
                     "Snow-Covered Plains", "Snow-Covered Island", "Snow-Covered Swamp",
                     "Snow-Covered Mountain", "Snow-Covered Forest"):
            self.assertTrue(app_module._is_basic_land_name(name), name)
        self.assertFalse(app_module._is_basic_land_name("Gaea's Cradle"))

    def test_fuzzy_mode_matches_other_art_but_keeps_foil_finish_strict(self) -> None:
        deck_id = self.add_deck("Finish-sensitive fuzzy deck")
        self.add_requirement(deck_id, name="Sol Ring", quantity=1, sid="archidekt-sol-ring-art")
        self.add_inventory("Jonathan", name="Sol Ring", sid="owned-normal-art", finish="normal")
        self.add_inventory("Jonathan", name="Sol Ring", sid="owned-foil-art", finish="foil")
        comparison, _ = app_module.deck_comparison(deck_id, "Jonathan", fuzzy=True)
        item = comparison[0]
        self.assertEqual(item["free_available"], 1)
        self.assertEqual([source["finish"] for source in item["sources"]], ["normal"])

    def test_fuzzy_assignment_updates_deck_entry_to_selected_inventory_printing(self) -> None:
        deck_id = self.add_deck("Alt-art deck")
        self.add_requirement(deck_id, name="Sol Ring", quantity=1, sid="archidekt-art-id")
        conn = self.connect()
        cur = conn.execute(
            """INSERT INTO inventory(scryfall_id,name,set_code,rarity,price,owner,quantity,finish,
               collector_number,tcgplayer_id,location,deck_id,for_vending)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,0)""",
            ("actual-alt-art-id", "Sol Ring", "SLD", "Rare", "8.00", "Jonathan", 1,
             "normal", "1234", "55555", "Binder C"),
        )
        inventory_id = int(cur.lastrowid)
        conn.commit()
        conn.close()

        response = self.client.post(
            f"/decks/{deck_id}/move-inventory",
            data={"csrf_token": self.csrf, "inventory_id": str(inventory_id), "quantity": "1", "fuzzy": "1"},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        row = conn.execute(
            "SELECT name,scryfall_id,set_code,collector_number,tcgplayer_id FROM deck_cards WHERE deck_id=?",
            (deck_id,),
        ).fetchone()
        conn.close()
        self.assertEqual((row["name"], row["scryfall_id"], row["set_code"], row["collector_number"], row["tcgplayer_id"]),
                         ("Sol Ring", "actual-alt-art-id", "SLD", "1234", "55555"))

    def test_fuzzy_assignment_updates_basic_land_art_but_keeps_generic_matching(self) -> None:
        deck_id = self.add_deck("Generic land deck")
        conn = self.connect()
        conn.execute(
            """INSERT INTO deck_cards(deck_id,name,quantity,scryfall_id,set_code,collector_number,category,finish,any_printing)
               VALUES(?,?,?,?,?,?,?,?,1)""",
            (deck_id, "Plains", 1, "generic-plains-art", "M21", "262", "Mainboard", "normal"),
        )
        cur = conn.execute(
            """INSERT INTO inventory(scryfall_id,name,set_code,rarity,price,owner,quantity,finish,
               collector_number,tcgplayer_id,location,deck_id,for_vending)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,0)""",
            ("actual-plains-art", "Plains", "UNF", "Basic Land", "0.25", "Jonathan", 1,
             "normal", "216", "33333", "Land Box"),
        )
        inventory_id = int(cur.lastrowid)
        conn.commit()
        conn.close()

        response = self.client.post(
            f"/decks/{deck_id}/move-inventory",
            data={"csrf_token": self.csrf, "inventory_id": str(inventory_id), "quantity": "1", "fuzzy": "0"},
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        row = conn.execute("SELECT scryfall_id,set_code,collector_number,any_printing FROM deck_cards WHERE deck_id=?", (deck_id,)).fetchone()
        conn.close()
        self.assertEqual((row["scryfall_id"], row["set_code"], row["collector_number"], row["any_printing"]),
                         ("actual-plains-art", "UNF", "216", 1))

    def test_deck_owner_migration_is_one_time_and_does_not_change_inventory_owner(self) -> None:
        deck_id = self.add_deck("Legacy deck", owner="Friend")
        inventory_id = self.add_inventory("Friend")
        conn = self.connect()
        # Simulate a database that already ran the erroneous v39.12 migration.
        conn.execute("INSERT OR IGNORE INTO people(name,active) VALUES('People Jonathan',1)")
        conn.execute("INSERT OR IGNORE INTO app_migrations(name,applied_at) VALUES('deck_single_owner_people_jonathan_v1',CURRENT_TIMESTAMP)")
        conn.execute("DELETE FROM app_migrations WHERE name='deck_single_owner_jonathan_v2'")
        conn.commit()
        conn.close()
        app_module.migrate_db()
        conn = self.connect()
        self.assertEqual(conn.execute("SELECT person_name FROM decklists WHERE id=?", (deck_id,)).fetchone()[0], "Jonathan")
        self.assertEqual(conn.execute("SELECT owner FROM inventory WHERE id=?", (inventory_id,)).fetchone()[0], "Friend")
        self.assertEqual(conn.execute("SELECT active FROM people WHERE name='Jonathan'").fetchone()[0], 1)
        legacy_alias = conn.execute("SELECT active FROM people WHERE name='People Jonathan'").fetchone()
        self.assertTrue(legacy_alias is None or legacy_alias[0] == 0)
        conn.execute("UPDATE decklists SET person_name='Friend' WHERE id=?", (deck_id,))
        conn.commit()
        conn.close()
        app_module.migrate_db()
        conn = self.connect()
        self.assertEqual(conn.execute("SELECT person_name FROM decklists WHERE id=?", (deck_id,)).fetchone()[0], "Friend")
        conn.close()

    def test_proxy_status_bulk_update_is_deck_scoped_and_export_preserves_identity(self) -> None:
        deck_id = self.add_deck("Proxy workflow deck")
        other_deck_id = self.add_deck("Unrelated proxy deck")
        self.add_requirement(deck_id, name="Sol Ring", quantity=2, sid="sol-ring-printing")
        self.add_requirement(deck_id, name="Arcane Signet", quantity=1, sid="arcane-signet-printing")
        self.add_requirement(other_deck_id, name="Protected card", quantity=3, sid="protected-printing")

        conn = self.connect()
        first_id = int(conn.execute(
            "SELECT id FROM deck_cards WHERE deck_id=? AND name='Sol Ring'", (deck_id,)
        ).fetchone()["id"])
        second_id = int(conn.execute(
            "SELECT id FROM deck_cards WHERE deck_id=? AND name='Arcane Signet'", (deck_id,)
        ).fetchone()["id"])
        other_id = int(conn.execute(
            "SELECT id FROM deck_cards WHERE deck_id=? AND name='Protected card'", (other_deck_id,)
        ).fetchone()["id"])
        conn.close()

        response = self.client.post(
            f"/decks/{deck_id}/cards/bulk",
            data={
                "csrf_token": self.csrf,
                "action": "proxy_status",
                "proxy_status": "wanted",
                "card_ids": [str(first_id), str(second_id), str(other_id)],
            },
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)

        conn = self.connect()
        statuses = {
            int(row["id"]): row["proxy_status"]
            for row in conn.execute(
                "SELECT id,proxy_status FROM deck_cards WHERE id IN (?,?,?)",
                (first_id, second_id, other_id),
            ).fetchall()
        }
        conn.close()
        self.assertEqual(statuses[first_id], "wanted")
        self.assertEqual(statuses[second_id], "wanted")
        self.assertEqual(statuses[other_id], "none")

        export = self.client.get(f"/decks/{deck_id}/proxies.csv", base_url="http://localhost")
        self.assertEqual(export.status_code, 200)
        self.assertEqual(export.mimetype, "text/csv")
        self.assertEqual(export.headers.get("Cache-Control"), "private, no-store")
        payload = export.get_data(as_text=True)
        self.assertIn("Sol Ring", payload)
        self.assertIn("Arcane Signet", payload)
        self.assertIn("sol-ring-printing", payload)
        self.assertIn("arcane-signet-printing", payload)
        self.assertIn("2", payload)
        self.assertNotIn("Protected card", payload)

    def test_proxy_status_validation_and_csrf_are_enforced(self) -> None:
        deck_id = self.add_deck("Proxy security deck")
        self.add_requirement(deck_id, name="Sol Ring", quantity=1, sid="sol-ring-security")
        conn = self.connect()
        card_id = int(conn.execute(
            "SELECT id FROM deck_cards WHERE deck_id=? AND name='Sol Ring'", (deck_id,)
        ).fetchone()["id"])
        conn.close()

        invalid = self.client.post(
            f"/decks/{deck_id}/cards/bulk",
            data={
                "csrf_token": self.csrf,
                "action": "proxy_status",
                "proxy_status": "inventory-owned",
                "card_ids": [str(card_id)],
            },
            base_url="http://localhost",
        )
        self.assertEqual(invalid.status_code, 302)
        missing_csrf = self.client.post(
            f"/decks/{deck_id}/cards/bulk",
            data={"action": "proxy_status", "proxy_status": "wanted", "card_ids": [str(card_id)]},
            base_url="http://localhost",
        )
        self.assertEqual(missing_csrf.status_code, 400)

        conn = self.connect()
        status = conn.execute(
            "SELECT proxy_status FROM deck_cards WHERE id=?", (card_id,)
        ).fetchone()["proxy_status"]
        conn.close()
        self.assertEqual(status, "none")

    def test_proxy_status_individual_edit_accepts_only_known_values(self) -> None:
        deck_id = self.add_deck("Single proxy edit")
        self.add_requirement(deck_id, name="Sol Ring", quantity=1, sid="sol-ring-single")
        conn = self.connect()
        card_id = int(conn.execute(
            "SELECT id FROM deck_cards WHERE deck_id=? AND name='Sol Ring'", (deck_id,)
        ).fetchone()["id"])
        conn.close()

        response = self.client.post(
            f"/decks/{deck_id}/cards/{card_id}/edit",
            data={
                "csrf_token": self.csrf,
                "name": "Sol Ring",
                "quantity": "1",
                "category": "Mainboard",
                "role_tags": "",
                "finish": "normal",
                "proxy_status": "proxied",
            },
            base_url="http://localhost",
        )
        self.assertEqual(response.status_code, 302)
        conn = self.connect()
        status = conn.execute(
            "SELECT proxy_status FROM deck_cards WHERE id=?", (card_id,)
        ).fetchone()["proxy_status"]
        conn.close()
        self.assertEqual(status, "proxied")


class DeckWorkspaceUiRegressionTests(unittest.TestCase):
    """Protect the deck builder's catalog picker and PostgreSQL allocation controls."""

    def test_deck_page_exposes_inventory_style_catalog_preview(self) -> None:
        template = (Path(__file__).resolve().parents[1] / "templates" / "deck_view.html").read_text(encoding="utf-8")
        self.assertIn('id="deckCatalogSearch"', template)
        self.assertIn('id="deckCatalogResults"', template)
        self.assertIn('id="deckCatalogPreview"', template)
        self.assertIn("url_for('catalog_search')", template)
        self.assertIn("name=\"scryfall_id\"", template)

    def test_postgres_mode_does_not_hide_inventory_assignment_controls(self) -> None:
        root = Path(__file__).resolve().parents[1]
        template = (root / "templates" / "deck_view.html").read_text(encoding="utf-8")
        inspector = (root / "templates" / "_card_inspector.html").read_text(encoding="utf-8")
        script = (root / "static" / "deck-card-inspector.js").read_text(encoding="utf-8")

        self.assertIn("{% include '_card_inspector.html' %}", template)
        self.assertIn('id="deckInspectorInventoryPanel"', inspector)
        self.assertIn('id="deckInspectorInventoryList"', inspector)
        self.assertIn('data-move-url=', inspector)
        self.assertIn("panel.dataset.deckEditable === '1'", script)
        self.assertIn("source.can_move === true", script)
        self.assertIn("deck-inspector-source-move-form", script)
        self.assertIn('name="deck_card_id"', script)
        self.assertNotIn("source.can_move and not postgres_mode", template)

    def test_card_inspector_has_permission_scoped_assign_action(self) -> None:
        root = Path(__file__).resolve().parents[1]
        inspector = (root / "static" / "deck-card-inspector.js").read_text(encoding="utf-8")
        template = (root / "templates" / "_card_inspector.html").read_text(encoding="utf-8")
        self.assertIn("deck-inspector-source-move-form", inspector)
        self.assertIn("panel.dataset.deckEditable === '1'", inspector)
        self.assertIn('name="csrf_token"', inspector)
        self.assertIn('data-move-url=', template)
        self.assertIn("deck is defined and deck is not none", template)



class DeckDeleteDialogUiTests(unittest.TestCase):
    def test_dashboard_uses_shared_delete_dialog_instead_of_per_card_inventory_controls(self) -> None:
        template = (Path(__file__).resolve().parents[1] / "templates" / "decks.html").read_text(encoding="utf-8")
        self.assertIn('id="deckDeleteDialog"', template)
        self.assertIn('id="deckDeleteDialogForm"', template)
        self.assertIn('name="delete_inventory" value="0"', template)
        self.assertIn('name="delete_inventory" value="1"', template)
        self.assertNotIn('type="checkbox" name="delete_inventory"', template)
        self.assertNotIn("deck-delete-inventory-option", template)

    def test_delete_dialog_explains_both_inventory_outcomes_and_keeps_safe_default(self) -> None:
        template = (Path(__file__).resolve().parents[1] / "templates" / "decks.html").read_text(encoding="utf-8")
        self.assertIn("Delete deck only", template)
        self.assertIn("Delete deck and assigned cards", template)
        self.assertIn("storage locations preserved", template)
        self.assertIn("Unassigned inventory and cards assigned to other decks will not be affected", template)
        self.assertIn("deckDeleteDialog.showModal()", template)
        self.assertIn("deckDeleteSafeButton.textContent = count > 0 ? 'Delete deck only' : 'Delete deck'", template)


if __name__ == "__main__":
    unittest.main()
