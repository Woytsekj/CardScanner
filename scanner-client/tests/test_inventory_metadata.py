"""Regression tests for scanner-client inventory metadata and retry behavior.

The scanner's OCR stack is heavyweight and initializes at import time. Stub the
three import-time-only OCR/hash helpers so these tests exercise the metadata and
SQLite/HTTP error paths without loading model weights.
"""
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_engine():
    imagehash = types.ModuleType("imagehash")
    easyocr = types.ModuleType("easyocr")
    easyocr.Reader = lambda *args, **kwargs: object()
    thefuzz = types.ModuleType("thefuzz")
    thefuzz.fuzz = types.SimpleNamespace()
    thefuzz.process = types.SimpleNamespace()
    with patch.dict(sys.modules, {"imagehash": imagehash, "easyocr": easyocr, "thefuzz": thefuzz}):
        spec = importlib.util.spec_from_file_location("scanner_engine_metadata_test", ROOT / "scanner_engine.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class ScannerMetadataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.eng = load_engine()

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.eng.INV_DB_NAME = str(root / "inventory.sqlite3")
        self.eng.QUEUE_FILE = str(root / "scan_queue.jsonl")
        self.eng.REJECTED_QUEUE_FILE = str(root / "scan_queue_rejected.jsonl")
        self.eng.SERVER_URL = "https://scanner-test.invalid"
        self.eng.SCANNER_API_KEY = "test-only-key"
        self.eng.SESSION_USERNAME = ""
        self.eng.SESSION_CSRF_TOKEN = ""
        self.eng.SESSION_AUTHENTICATED = False
        self.match = {
            "id": "scryfall-123", "name": "Sol Ring", "set": "C21",
            "rarity": "uncommon", "collector_number": "123", "tcg_id": "555",
        }

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_person_account_and_location_normalization(self):
        people = self.eng._normalize_person_options([
            {"id": 5, "name": "Andrew", "account_id": 2, "account_name": "andrew"},
            {"id": 6, "name": "Guest", "account_id": 3, "account_name": "guest"},
            "Legacy Person",
        ])
        self.assertEqual([p["name"] for p in people], ["Andrew", "Guest", "Legacy Person"])
        self.assertEqual(people[0]["account_id"], 2)
        locations = self.eng._normalize_location_options(["Binder", {"id": 4, "name": "Long Box"}, {"id": 4, "name": "Long Box"}])
        self.assertEqual(len(locations), 2)
        self.assertEqual(locations[1]["id"], 4)

    def test_local_inventory_quantity_dedupes_by_location_and_vending(self):
        first = self.eng.save_to_local_inventory(self.match, "1.25", "Andrew", "normal", 2,
            person_id=5, account_id=2, location="Binder", is_vending=False)
        second = self.eng.save_to_local_inventory(self.match, "1.25", "Andrew", "normal", 1,
            person_id=5, account_id=2, location="Binder", is_vending=False)
        other_location = self.eng.save_to_local_inventory(self.match, "1.25", "Andrew", "normal", 1,
            person_id=5, account_id=2, location="Long Box", is_vending=False)
        vending = self.eng.save_to_local_inventory(self.match, "1.25", "Andrew", "normal", 1,
            person_id=5, account_id=2, location="Binder", is_vending=True)
        self.assertEqual((first["quantity"], second["quantity"], other_location["quantity"], vending["quantity"]), (2, 3, 1, 1))

    def test_remote_payload_contains_account_location_and_vending_fields(self):
        captured = {}
        def accept(payload):
            captured.update(payload)
            return {"success": True, "quantity": 2}
        with patch.object(self.eng, "post_remote_scan", side_effect=accept):
            result = self.eng.save_scan(self.match, "1.25", "Andrew", "normal", 2,
                person_id=5, account_id=2, location="Binder", location_id=7, is_vending=True)
        self.assertEqual(result["mode"], "server")
        self.assertEqual(captured["person_id"], 5)
        self.assertEqual(captured["account_id"], 2)
        self.assertEqual(captured["location"], "Binder")
        self.assertEqual(captured["location_id"], 7)
        self.assertTrue(captured["is_vending"])
        self.assertTrue(captured["vending"])

    def test_account_price_response_preserves_local_printing_finish_metadata(self):
        self.eng.SCANNER_API_KEY = ""
        self.eng.SESSION_USERNAME = "alice"
        self.eng.SESSION_CSRF_TOKEN = "csrf"
        self.eng.SESSION_AUTHENTICATED = True
        response = self.eng.requests.Response()
        response.status_code = 200
        response._content = b'{"success":true,"tcgplayer_id":"555","normal":1.25,"foil":2.5}'
        match = dict(self.match, finishes=["foil"])
        with patch.object(self.eng, "server_request", return_value=response):
            result = self.eng.get_remote_card_pricing(match)
        self.assertEqual(result["finishes"], ["foil"])
        self.assertEqual(match["server_finishes"], ["foil"])

    def test_account_card_price_404_does_not_fall_back_to_shared_key_endpoint(self):
        self.eng.SCANNER_API_KEY = ""
        self.eng.SESSION_USERNAME = "alice"
        self.eng.SESSION_CSRF_TOKEN = "csrf"
        self.eng.SESSION_AUTHENTICATED = True
        response = self.eng.requests.Response()
        response.status_code = 404
        match = dict(self.match)
        with patch.object(self.eng, "server_request", return_value=response) as request, \
             patch.object(self.eng, "_request_scryfall_card", side_effect=AssertionError("account mode must not use legacy fallback")):
            self.assertIsNone(self.eng.get_remote_card_pricing(match))
        request.assert_called_once_with(
            "GET", "/api/scanner/mobile/price/scryfall-123",
            timeout=self.eng.REQUEST_TIMEOUT,
        )

    def test_legacy_card_price_fallback_uses_server_request(self):
        self.eng.SESSION_AUTHENTICATED = False
        self.eng.SCANNER_API_KEY = "test-only-key"
        first = self.eng.requests.Response()
        first.status_code = 404
        second = self.eng.requests.Response()
        second.status_code = 200
        second._content = b'{"success":true,"normal":1.25,"foil":2.5,"source_updated":"2026-12-01"}'
        match = dict(self.match)
        with patch.object(self.eng, "server_request", side_effect=[first, second]) as request, \
             patch.object(self.eng, "_request_scryfall_card", return_value={"tcgplayer_id": "555", "finishes": ["nonfoil", "foil"]}):
            result = self.eng.get_remote_card_pricing(match)
        self.assertEqual(result["normal"], 1.25)
        self.assertEqual(result["tcgplayer_id"], "555")
        self.assertEqual(match["tcg_id"], "555")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[1].args, ("GET", "/api/price/555"))

    def test_account_session_uses_synced_prices_without_legacy_price_endpoint(self):
        self.eng.SCANNER_API_KEY = ""
        self.eng.SESSION_USERNAME = "alice"
        self.eng.SESSION_CSRF_TOKEN = "csrf"
        self.eng.SESSION_AUTHENTICATED = True
        self.eng.tcg_prices["555"] = {"normal": 1.25, "foil": 2.50}
        with patch.object(self.eng, "server_request", side_effect=AssertionError("account mode must not call the legacy price API")):
            self.assertEqual(
                self.eng.get_remote_prices("555"),
                {"normal": 1.25, "foil": 2.50},
            )

    def test_legacy_key_still_uses_legacy_price_endpoint(self):
        self.eng.SESSION_AUTHENTICATED = False
        self.eng.SCANNER_API_KEY = "test-only-key"
        response = self.eng.requests.Response()
        response.status_code = 200
        response._content = b'{"success":true,"normal":1.25,"foil":2.5}'
        with patch.object(self.eng, "server_request", return_value=response) as request:
            self.assertEqual(self.eng.get_remote_prices("555"), {"normal": 1.25, "foil": 2.5})
        request.assert_called_once_with("GET", "/api/price/555", timeout=self.eng.REQUEST_TIMEOUT)

    def test_http_409_validation_failure_is_not_queued(self):
        response = self.eng.requests.Response()
        response.status_code = 409
        response._content = b'{"success":false,"error":"Deck conflict"}'
        http_error = self.eng.requests.HTTPError("409 conflict", response=response)
        with patch.object(self.eng, "post_remote_scan", side_effect=http_error), \
             patch.object(self.eng, "queue_scan", side_effect=AssertionError("must not queue a 409")):
            result = self.eng.save_scan(self.match, "1.25", "Andrew", "normal", is_vending=True)
        self.assertFalse(result["success"])
        self.assertEqual(result["mode"], "rejected")
        self.assertIn("Deck conflict", result["error"])

    def test_immediate_validation_rejection_is_not_queued(self):
        with patch.object(self.eng, "post_remote_scan", side_effect=self.eng.ScannerAPIRejected("Deck-assigned card cannot be vending")), \
             patch.object(self.eng, "queue_scan", side_effect=AssertionError("must not queue a rejected scan")):
            result = self.eng.save_scan(self.match, "1.25", "Andrew", "normal", person_id=5, account_id=2,
                location="Binder", is_vending=True)
        self.assertFalse(result["success"])
        self.assertEqual(result["mode"], "rejected")

    def test_account_session_posts_to_authorized_mobile_route_with_csrf_not_shared_key(self):
        self.eng.SCANNER_API_KEY = ""
        self.eng.SESSION_USERNAME = "alice"
        self.eng.SESSION_CSRF_TOKEN = "session-csrf"
        self.eng.SESSION_AUTHENTICATED = True
        response = self.eng.requests.Response()
        response.status_code = 200
        response._content = b'{"success":true,"quantity":1}'
        with patch.object(self.eng.SERVER_SESSION, "request", return_value=response) as request:
            result = self.eng.post_remote_scan({"scan_id": "scan-1"})
        self.assertTrue(result["success"])
        args, kwargs = request.call_args
        self.assertEqual(args[0], "POST")
        self.assertTrue(args[1].endswith("/api/scanner/mobile/scan"))
        self.assertEqual(kwargs["headers"]["X-CSRFToken"], "session-csrf")
        self.assertNotIn("X-Scanner-API-Key", kwargs["headers"])

    def test_account_session_queue_replays_only_for_originating_account(self):
        self.eng.SCANNER_API_KEY = ""
        self.eng.SESSION_USERNAME = "alice"
        self.eng.SESSION_CSRF_TOKEN = "csrf"
        self.eng.SESSION_AUTHENTICATED = True
        records = [
            {"account_username": "alice", "auth_mode": "account", "payload": {"scan_id": "alice-1"}},
            {"account_username": "bob", "auth_mode": "account", "payload": {"scan_id": "bob-1"}},
            {"account_username": None, "auth_mode": "legacy-key", "payload": {"scan_id": "legacy-1"}},
        ]
        Path(self.eng.QUEUE_FILE).write_text(
            "".join(json.dumps(item) + "\n" for item in records), encoding="utf-8"
        )
        sent = []
        with patch.object(self.eng, "post_remote_scan", side_effect=lambda payload: sent.append(payload) or {"success": True}):
            count = self.eng.flush_pending_queue()
        self.assertEqual(count, 1)
        self.assertEqual([item["scan_id"] for item in sent], ["alice-1"])
        remaining = [json.loads(line) for line in Path(self.eng.QUEUE_FILE).read_text(encoding="utf-8").splitlines()]
        self.assertEqual([item["account_username"] for item in remaining], ["bob", None])

    def test_expired_account_session_keeps_pending_scans_for_next_login(self):
        self.eng.SCANNER_API_KEY = ""
        self.eng.SESSION_USERNAME = "alice"
        self.eng.SESSION_CSRF_TOKEN = "csrf"
        self.eng.SESSION_AUTHENTICATED = True
        record = {"account_username": "alice", "auth_mode": "account", "payload": {"scan_id": "pending-1"}}
        Path(self.eng.QUEUE_FILE).write_text(json.dumps(record) + "\n", encoding="utf-8")
        response = self.eng.requests.Response()
        response.status_code = 401
        error = self.eng.requests.HTTPError("session expired", response=response)
        with patch.object(self.eng, "post_remote_scan", side_effect=error):
            self.assertEqual(self.eng.flush_pending_queue(), 0)
        remaining = [json.loads(line) for line in Path(self.eng.QUEUE_FILE).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(remaining, [record])
        self.assertFalse(Path(self.eng.REJECTED_QUEUE_FILE).exists())

    def test_queued_validation_rejection_is_preserved_and_does_not_block_queue(self):
        payload = {"name": "Sol Ring", "is_vending": True}
        Path(self.eng.QUEUE_FILE).write_text(json.dumps(payload) + "\n", encoding="utf-8")
        with patch.object(self.eng, "post_remote_scan", side_effect=self.eng.ScannerAPIRejected("Deck conflict")):
            self.eng.flush_pending_queue()
        rejected_path = Path(self.eng.REJECTED_QUEUE_FILE)
        self.assertTrue(rejected_path.exists())
        record = json.loads(rejected_path.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(record["payload"], payload)
        self.assertIn("Deck conflict", record["error"])
        self.assertFalse(Path(self.eng.QUEUE_FILE).exists())


if __name__ == "__main__":
    unittest.main()
