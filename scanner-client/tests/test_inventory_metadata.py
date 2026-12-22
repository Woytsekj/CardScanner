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
        self.eng.SESSION_FILE = str(root / "scanner_session.json")
        self.eng.SERVER_URL = "https://scanner-test.invalid"
        self.eng.SESSION_USERNAME = "alice"
        self.eng.SESSION_CSRF_TOKEN = "test-session-csrf"
        self.eng.SESSION_AUTHENTICATED = True
        self.match = {
            "id": "scryfall-123", "name": "Sol Ring", "set": "C21",
            "rarity": "uncommon", "collector_number": "123", "tcg_id": "555",
        }

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_login_rejects_a_redirect_back_to_login_and_reports_server_message(self):
        login_page = self.eng.requests.Response()
        login_page.status_code = 200
        login_page.url = f"{self.eng.SERVER_URL}/login"
        login_page._content = (
            b'<meta name="csrf-token" content="initial-csrf">'
            b'<form><input name="username"></form>'
        )

        rejected_login = self.eng.requests.Response()
        rejected_login.status_code = 200
        rejected_login.url = f"{self.eng.SERVER_URL}/login?next=%2Fscanner%2Fmobile%2F"
        rejected_login._content = (
            b'<div class="status error-text">Invalid username or password.</div>'
            b'<meta name="csrf-token" content="login-page-csrf">'
        )

        with patch.object(self.eng.SERVER_SESSION, "get", return_value=login_page), \
             patch.object(self.eng.SERVER_SESSION, "post", return_value=rejected_login):
            result = self.eng.login_to_server("alice", "not-the-password")

        self.assertFalse(result["success"])
        self.assertIn("Invalid username or password.", result["error"])
        self.assertFalse(self.eng.SESSION_AUTHENTICATED)
        self.assertEqual(self.eng.SESSION_USERNAME, "")

    def test_debug_login_trace_excludes_password_and_csrf_values(self):
        login_page = self.eng.requests.Response()
        login_page.status_code = 200
        login_page.url = f"{self.eng.SERVER_URL}/login"
        login_page._content = b'<meta name="csrf-token" content="SECRET-CSRF-TOKEN">'

        rejected_login = self.eng.requests.Response()
        rejected_login.status_code = 200
        rejected_login.url = f"{self.eng.SERVER_URL}/login"
        rejected_login._content = (
            b'<div class="status error-text">Invalid username or password.</div>'
        )

        old_debug = self.eng.DEBUG_MODE
        old_callback = self.eng._DEBUG_CALLBACK
        try:
            self.eng.set_debug_mode(True)
            with (
                patch.object(self.eng.SERVER_SESSION, "get", return_value=login_page),
                patch.object(
                    self.eng.SERVER_SESSION, "post",
                    side_effect=RuntimeError(f"transport error password={password}"),
                ),
                redirect_stdout(stream),
            ):
                result = self.eng.login_to_server("alice", password)

            trace = "\\n".join([stream.getvalue(), *self.eng.get_debug_history()])
            self.assertNotIn(password, trace)
            self.assertNotIn(password, result["error"])
            self.assertIn("password=<redacted>", result["error"])
        finally:
            self.eng.set_debug_mode(old_debug, old_callback)


if __name__ == "__main__":
    unittest.main()
