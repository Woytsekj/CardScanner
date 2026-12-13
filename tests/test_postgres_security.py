"""Regression tests for the code-scanning (CodeQL) alerts."""

from __future__ import annotations

import os
import time
import unittest
from unittest.mock import patch

from postgres.postgres_db import close_pool, open_pool, run_migrations
from postgres.user_errors import UserInputError

SECRET_DETAIL = "relation app.secret_table at /data/private.db"


@unittest.skipUnless(
    os.environ.get("CARD_SCANNER_POSTGRES_DSN")
    and os.environ.get("CARD_SCANNER_DATABASE_BACKEND") == "postgres",
    "Run with the PostgreSQL backend and development DSN configured",
)
class CodeScanningRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        open_pool()
        run_migrations()

        import app as app_module

        cls.app_module = app_module
        app_module.app.config["TESTING"] = True

    @classmethod
    def tearDownClass(cls):
        close_pool()

    def test_next_url_cannot_leave_the_site(self):
        safe_next_url = self.app_module.safe_next_url
        for value in (
            "https://evil.example", "//evil.example", "/\\evil.example",
            "\\/evil.example", "\\\\evil.example", "/\t/evil.example",
        ):
            with self.subTest(value=value):
                result = safe_next_url(value)
                self.assertFalse(result.replace("\t", "").startswith("//"), result)
                self.assertNotIn("\\", result)
                self.assertNotIn("://", result)
        self.assertEqual(safe_next_url("/vending?owner=Me&page=2"), "/vending?owner=Me&page=2")

    def test_long_hostile_input_is_handled_quickly(self):
        app_module = self.app_module
        spaces = " " * 50_000
        zeros = "0" * 50_000
        started = time.perf_counter()
        app_module.parse_text_decklist(f"1{spaces}x{spaces}")
        app_module.parse_text_decklist(f"1 Card{spaces}(SET{spaces}!")
        app_module._scanner_mobile_normalize_collector_number(zeros + "!")
        app_module._scanner_mobile_parse_footer_metadata(zeros + "!")
        self.assertLess(time.perf_counter() - started, 5)

    def test_numbers_and_deck_lines_parse_as_before(self):
        normalize = self.app_module._scanner_mobile_normalize_collector_number
        self.assertEqual(normalize("0175/281"), "175")
        self.assertEqual(normalize("EOE-0007a"), "7a")
        self.assertEqual(normalize("000"), "0")
        cards = self.app_module.parse_text_decklist("4x Xantid Swarm (ONS) 297\n2 x Opt")
        self.assertEqual(
            [(card["name"], card["quantity"]) for card in cards],
            [("Xantid Swarm", 4), ("Opt", 2)],
        )

    def test_scan_errors_only_return_messages_meant_for_users(self):
        app_module = self.app_module
        client = app_module.app.test_client()
        with patch.object(app_module, "SCANNER_API_KEY", "k" * 32), \
                patch.object(app_module, "check_api_key", return_value=True):
            for error, expected in (
                (UserInputError("is_vending must be true or false"), "is_vending must be true or false"),
                (ValueError(SECRET_DETAIL), None),
                (RuntimeError(SECRET_DETAIL), None),
            ):
                with self.subTest(error=type(error).__name__), \
                        patch.object(app_module, "insert_or_increment_scan", side_effect=error):
                    single = client.post("/api/scan", json={}).get_data(as_text=True)
                    batch = client.post("/api/scan/batch", json={"scans": [{}]}).get_data(as_text=True)
                    for body in (single, batch):
                        self.assertNotIn("secret_table", body)
                        if expected:
                            self.assertIn(expected, body)

    def test_scanner_download_errors_hide_internal_details(self):
        app_module = self.app_module
        client = app_module.app.test_client()
        with patch.object(app_module, "SCANNER_API_KEY", "k" * 32), \
                patch.object(app_module, "check_api_key", return_value=True), \
                patch.object(
                    app_module, "_scanner_client_art_snapshot",
                    side_effect=RuntimeError(SECRET_DETAIL),
                ):
            download = client.get("/api/scanner/client-data/mtg_art_hashes.db")
            manifest = client.get("/api/scanner/client-data/manifest")
        self.assertEqual(download.status_code, 503)
        self.assertNotIn("secret_table", download.get_data(as_text=True))
        self.assertNotIn("secret_table", manifest.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
