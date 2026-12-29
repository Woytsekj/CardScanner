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


def load_engine(disable_ocr=False):
    imagehash = types.ModuleType("imagehash")
    easyocr = types.ModuleType("easyocr")
    easyocr.Reader = lambda *args, **kwargs: object()
    thefuzz = types.ModuleType("thefuzz")
    thefuzz.fuzz = types.SimpleNamespace()
    thefuzz.process = types.SimpleNamespace()
    env = {"MTG_SCANNER_DISABLE_OCR": "1" if disable_ocr else "0"}
    with (
        patch.dict(sys.modules, {
            "imagehash": imagehash,
            "easyocr": easyocr,
            "thefuzz": thefuzz,
        }),
        patch.dict(os.environ, env, clear=False),
    ):
        spec = importlib.util.spec_from_file_location(
            f"scanner_engine_metadata_test_{'lite' if disable_ocr else 'full'}",
            ROOT / "scanner_engine.py",
        )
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

    def test_printing_review_key_is_qt_safe_for_unsigned_64_bit_hashes(self):
        card = {
            "id": "scryfall-high-bit",
            "name": "High Bit Test",
            "_hash_int": (1 << 63) + 12345,
        }

        key = self.eng.printing_review_key(card)

        self.assertEqual(key, "scryfall:scryfall-high-bit")
        self.assertIsInstance(key, str)
        self.assertNotIn(str(card["_hash_int"]), key)

    def test_printing_review_key_has_a_stable_fallback_without_scryfall_id(self):
        key = self.eng.printing_review_key({
            "name": "Sol Ring", "set": "C21", "collector_number": "123",
        })
        self.assertEqual(key, "printing:sol ring|c21|123")

    def test_etched_finish_requires_explicit_printing_metadata(self):
        self.assertFalse(self.eng.supports_print_finish("etched", []))
        self.assertFalse(
            self.eng.supports_print_finish("etched", ["nonfoil", "foil"])
        )
        self.assertTrue(
            self.eng.supports_print_finish("etched", ["nonfoil", "etched"])
        )
        self.assertEqual(self.eng.choose_supported_print_finish("etched", []), "normal")
        self.assertEqual(
            self.eng.choose_supported_print_finish("etched", ["nonfoil", "foil"]),
            "normal",
        )
        self.assertEqual(
            self.eng.choose_supported_print_finish("etched", ["nonfoil", "etched"]),
            "etched",
        )

    def test_lite_engine_starts_without_easyocr_or_pytorch(self):
        original_import_module = importlib.import_module

        def reject_ocr_import(name, *args, **kwargs):
            if str(name).split(".", 1)[0] in {
                "easyocr", "torch", "torchvision", "torchaudio"
            }:
                raise AssertionError(
                    f"Lite mode must not import optional OCR package: {name}"
                )
            return original_import_module(name, *args, **kwargs)

        with patch.object(importlib, "import_module", side_effect=reject_ocr_import):
            lite = load_engine(disable_ocr=True)

        self.assertFalse(lite.OCR_AVAILABLE)
        self.assertIsNone(lite.easyocr)
        self.assertIsNone(lite.torch)
        self.assertIsNone(lite.reader)
        self.assertEqual(lite._read_best_title(object()), ("", 0.0, ""))
        self.assertEqual(lite._read_metadata_fallback(object()), ("", None))

    def test_account_vending_default_is_loaded_from_scanner_options(self):
        class OptionsResponse:
            def __init__(self, enabled):
                self.enabled = enabled

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "success": True,
                    "people": [],
                    "locations": [],
                    "scanner_vending_default": self.enabled,
                }

        for enabled in (False, True):
            with (
                patch.object(self.eng, "SERVER_URL", "https://scanner-test.invalid"),
                patch.object(self.eng, "server_authenticated", return_value=True),
                patch.object(
                    self.eng,
                    "server_request",
                    return_value=OptionsResponse(enabled),
                ),
            ):
                options = self.eng.fetch_scanner_options()
            self.assertTrue(options["options_endpoint_ok"])
            self.assertIs(options["scanner_vending_default"], enabled)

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

    def test_login_explains_a_turnstile_check_the_desktop_app_cannot_complete(self):
        login_page = self.eng.requests.Response()
        login_page.status_code = 200
        login_page.url = f"{self.eng.SERVER_URL}/login"
        login_page._content = (
            b'<meta name="csrf-token" content="initial-csrf">'
            b'<div class="cf-turnstile" data-sitekey="0xSITE"></div>'
        )
        rejected_login = self.eng.requests.Response()
        rejected_login.status_code = 200
        rejected_login.url = f"{self.eng.SERVER_URL}/login"
        rejected_login._content = (
            b'<div class="status error-text">Verification failed. Please complete the check and try again.</div>'
        )
        with patch.object(self.eng.SERVER_SESSION, "get", return_value=login_page), \
             patch.object(self.eng.SERVER_SESSION, "post", return_value=rejected_login):
            result = self.eng.login_to_server("alice", "valid-password")
        self.assertFalse(result["success"])
        self.assertIn("Cloudflare Turnstile", result["error"])
        self.assertNotIn("try again", result["error"].lower())
        self.assertFalse(self.eng.SESSION_AUTHENTICATED)

    def test_turnstile_message_is_allowlisted_and_survives_exception_sanitization(self):
        message = self.eng._TURNSTILE_UNSUPPORTED_MESSAGE
        self.assertIn(message, self.eng._SAFE_EXCEPTION_MESSAGES)
        self.assertEqual(self.eng._safe_exception_message(RuntimeError(message)), message)
        self.assertNotIn("details omitted", self.eng._safe_exception_message(RuntimeError(message)))

    def test_sanitization_still_omits_text_that_only_resembles_the_turnstile_message(self):
        message = self.eng._TURNSTILE_UNSUPPORTED_MESSAGE
        lookalikes = (
            message + " token=LOOKALIKE-SECRET",
            "LOOKALIKE-SECRET " + message,
            message[:-1],
            "Cloudflare Turnstile verification failed LOOKALIKE-SECRET",
        )
        for text in lookalikes:
            with self.subTest(text=text):
                shown = self.eng._safe_exception_message(RuntimeError(text))
                self.assertEqual(shown, "RuntimeError (details omitted for security)")
                self.assertNotIn("LOOKALIKE-SECRET", shown)
        # Allowlist matching is by exact string, not by substring or by exception type.
        self.assertEqual(
            self.eng._safe_exception_message(RuntimeError(message, "extra")),
            "RuntimeError (details omitted for security)",
        )

    def test_turnstile_login_failure_shows_fixed_text_and_never_the_server_page_text(self):
        login_page = self.eng.requests.Response()
        login_page.status_code = 200
        login_page.url = f"{self.eng.SERVER_URL}/login"
        login_page._content = (
            b'<meta name="csrf-token" content="initial-csrf">'
            b'<div class="cf-turnstile" data-sitekey="0xSITE"></div>'
        )
        rejected_login = self.eng.requests.Response()
        rejected_login.status_code = 200
        rejected_login.url = f"{self.eng.SERVER_URL}/login"
        rejected_login._content = (
            b'<div class="status error-text">Verification failed. SERVER-SUPPLIED-SECRET</div>'
        )
        with patch.object(self.eng.SERVER_SESSION, "get", return_value=login_page), \
             patch.object(self.eng.SERVER_SESSION, "post", return_value=rejected_login):
            result = self.eng.login_to_server("alice", "valid-password")
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], self.eng._TURNSTILE_UNSUPPORTED_MESSAGE)
        self.assertNotIn("details omitted", result["error"])
        self.assertNotIn("SERVER-SUPPLIED-SECRET", result["error"])

    def test_unrelated_login_failure_text_is_still_omitted_for_security(self):
        login_page = self.eng.requests.Response()
        login_page.status_code = 200
        login_page.url = f"{self.eng.SERVER_URL}/login"
        login_page._content = b'<meta name="csrf-token" content="initial-csrf">'
        rejected_login = self.eng.requests.Response()
        rejected_login.status_code = 200
        rejected_login.url = f"{self.eng.SERVER_URL}/login"
        rejected_login._content = (
            b'<div class="status error-text">Unreviewed server text UNREVIEWED-SECRET</div>'
        )
        with patch.object(self.eng.SERVER_SESSION, "get", return_value=login_page), \
             patch.object(self.eng.SERVER_SESSION, "post", return_value=rejected_login):
            result = self.eng.login_to_server("alice", "valid-password")
        self.assertFalse(result["success"])
        self.assertNotIn("UNREVIEWED-SECRET", result["error"])
        self.assertIn("details omitted", result["error"])

    def test_every_fixed_raise_message_is_allowlisted_or_deliberately_hidden(self):
        import ast
        source = Path(self.eng.__file__).read_text(encoding="utf-8")
        found = {}
        for node in ast.walk(ast.parse(source)):
            if not (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and node.exc.args):
                continue
            stack = [node.exc.args[0]]
            while stack:
                part = stack.pop()
                if isinstance(part, ast.JoinedStr):
                    continue  # interpolated text is never allowlisted
                if isinstance(part, ast.Call) and getattr(part.func, "attr", "") == "get":
                    continue  # dictionary keys, not messages
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    found.setdefault(part.value, node.lineno)
                stack.extend(ast.iter_child_nodes(part))
        deliberately_hidden = set()  # add a message here only with a reason it must stay hidden
        missing = {
            text: line for text, line in found.items()
            if text not in self.eng._SAFE_EXCEPTION_MESSAGES and text not in deliberately_hidden
        }
        self.assertEqual(
            missing, {},
            "These messages are raised but would be shown as 'details omitted'. Add each to "
            "_SAFE_EXCEPTION_MESSAGES (fixed text only) or to deliberately_hidden: %r" % missing,
        )

    def test_allowlist_holds_only_fixed_text_without_secrets_or_placeholders(self):
        for text in self.eng._SAFE_EXCEPTION_MESSAGES:
            with self.subTest(text=text):
                self.assertIs(type(text), str)
                self.assertLess(len(text), 400)
                self.assertNotRegex(text, r"[{}%]|https?://\S+\.\S+|\bpassword\s*[=:]|token\s*[=:]|secret", )
                self.assertNotIn("\n", text)

    def test_previously_hidden_sign_in_messages_now_reach_the_user(self):
        for text in (
            "The sign-in expired. Please sign in again.",
            "That code was not accepted.",
            "Saved session has expired; please sign in again.",
            "Sign in to CardScanner before using server features",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.eng._safe_exception_message(RuntimeError(text)), text)

    def test_server_supplied_login_text_is_still_hidden_even_next_to_a_fixed_message(self):
        for text in (
            "Account locked until 12:00. SERVER-SUPPLIED-SECRET",
            "That code was not accepted. SERVER-SUPPLIED-SECRET",
            "SERVER-SUPPLIED-SECRET That code was not accepted.",
        ):
            with self.subTest(text=text):
                shown = self.eng._safe_exception_message(RuntimeError(text))
                self.assertEqual(shown, "RuntimeError (details omitted for security)")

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
            with patch.object(self.eng.SERVER_SESSION, "get", return_value=login_page), \
                 patch.object(self.eng.SERVER_SESSION, "post", return_value=rejected_login):
                self.eng.login_to_server("alice", "SUPER-SECRET-PASSWORD")

            trace = "\\n".join(self.eng.get_debug_history())
            self.assertIn("GET /login", trace)
            self.assertIn("POST /login", trace)
            self.assertNotIn("SUPER-SECRET-PASSWORD", trace)
            self.assertNotIn("SECRET-CSRF-TOKEN", trace)
        finally:
            self.eng.set_debug_mode(old_debug, old_callback)

    def test_login_marks_session_authenticated_only_after_scanner_api_accepts_it(self):
        login_page = self.eng.requests.Response()
        login_page.status_code = 200
        login_page.url = f"{self.eng.SERVER_URL}/login"
        login_page._content = b'<meta name="csrf-token" content="initial-csrf">'

        login_redirect = self.eng.requests.Response()
        login_redirect.status_code = 200
        login_redirect.url = f"{self.eng.SERVER_URL}/scanner/mobile/"
        login_redirect._content = b'<meta name="csrf-token" content="authenticated-csrf">'

        scanner_page = self.eng.requests.Response()
        scanner_page.status_code = 200
        scanner_page.url = f"{self.eng.SERVER_URL}/scanner/mobile/"
        scanner_page._content = b'<meta name="csrf-token" content="authenticated-csrf">'

        options = self.eng.requests.Response()
        options.status_code = 200
        options.url = f"{self.eng.SERVER_URL}/api/scanner/mobile/options"
        options._content = b'{"success":true,"people":[{"id":5,"name":"Alice","account_id":"alice"}],"locations":[]}'

        with patch.object(self.eng.SERVER_SESSION, "get", side_effect=[login_page, scanner_page, options]), \
             patch.object(self.eng.SERVER_SESSION, "post", return_value=login_redirect):
            result = self.eng.login_to_server("alice", "valid-password")

        self.assertTrue(result["success"])
        self.assertTrue(self.eng.SESSION_AUTHENTICATED)
        self.assertEqual(self.eng.SESSION_USERNAME, "alice")
        self.assertEqual(self.eng.SESSION_CSRF_TOKEN, "authenticated-csrf")
        self.assertEqual(result["people"][0]["name"], "Alice")

    def _response(self, url, content):
        response = self.eng.requests.Response()
        response.status_code = 200
        response.url = f"{self.eng.SERVER_URL}{url}"
        response._content = content
        return response

    def test_login_with_two_step_asks_for_a_code_and_finishes_after_it(self):
        login_page = self._response("/login", b'<meta name="csrf-token" content="initial-csrf">')
        code_step = self._response("/login/mfa", b'<meta name="csrf-token" content="mfa-csrf">')
        signed_in = self._response("/scanner/mobile/", b'<meta name="csrf-token" content="authenticated-csrf">')
        options = self._response(
            "/api/scanner/mobile/options",
            b'{"success":true,"people":[{"id":5,"name":"Alice","account_id":"alice"}],"locations":[]}',
        )
        with patch.object(self.eng.SERVER_SESSION, "get", side_effect=[login_page]) as get, \
             patch.object(self.eng.SERVER_SESSION, "post", return_value=code_step):
            first = self.eng.login_to_server("alice", "valid-password")
        self.assertFalse(first["success"])
        self.assertTrue(first["mfa_required"])
        self.assertFalse(self.eng.SESSION_AUTHENTICATED)

        with patch.object(self.eng.SERVER_SESSION, "get", side_effect=[code_step, signed_in, options]), \
             patch.object(self.eng.SERVER_SESSION, "post", return_value=signed_in) as post:
            second = self.eng.submit_mfa_code("123456")
        self.assertTrue(second["success"])
        self.assertTrue(self.eng.SESSION_AUTHENTICATED)
        self.assertEqual(self.eng.SESSION_USERNAME, "alice")
        self.assertEqual(post.call_args.kwargs["data"], {"code": "123456", "csrf_token": "mfa-csrf"})

    def test_a_wrong_two_step_code_ends_the_sign_in_with_the_server_message(self):
        code_step = self._response("/login/mfa", b'<meta name="csrf-token" content="mfa-csrf">')
        self.eng._MFA_PENDING_USERNAME = "alice"
        back = self._response(
            "/login/mfa",
            b'<div class="status error-text" role="alert">That code was not valid.</div>',
        )
        with patch.object(self.eng.SERVER_SESSION, "get", return_value=code_step), \
             patch.object(self.eng.SERVER_SESSION, "post", return_value=back):
            result = self.eng.submit_mfa_code("000000")
        self.assertFalse(result["success"])
        self.assertIn("That code was not valid.", result["error"])
        self.assertFalse(self.eng.SESSION_AUTHENTICATED)

    def test_account_that_still_has_to_set_up_two_step_is_told_to_use_the_website(self):
        login_page = self._response("/login", b'<meta name="csrf-token" content="initial-csrf">')
        setup = self._response("/login/mfa/setup", b"")
        with patch.object(self.eng.SERVER_SESSION, "get", return_value=login_page), \
             patch.object(self.eng.SERVER_SESSION, "post", return_value=setup):
            result = self.eng.login_to_server("alice", "valid-password")
        self.assertFalse(result["success"])
        self.assertIn("set up two-step login", result["error"])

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

    def test_scryfall_image_metadata_returns_front_and_back_for_double_faced_cards(self):
        card = {
            "id": "double-faced-test",
            "name": "Daybound // Nightbound",
            "layout": "transform",
            "card_faces": [
                {"name": "Daybound", "image_uris": {"normal": "https://img.example/front.jpg"}},
                {"name": "Nightbound", "image_uris": {"normal": "https://img.example/back.jpg"}},
            ],
        }
        metadata = self.eng.scryfall_printing_image_metadata(card)
        self.assertEqual(metadata["layout"], "transform")
        self.assertEqual(metadata["image_url"], "https://img.example/front.jpg")
        self.assertEqual(metadata["face_names"], ["Daybound", "Nightbound"])
        self.assertEqual(
            [(face["side"], face["name"], face["image_url"]) for face in metadata["image_faces"]],
            [
                ("Front", "Daybound", "https://img.example/front.jpg"),
                ("Back", "Nightbound", "https://img.example/back.jpg"),
            ],
        )

    def test_single_faced_adventure_does_not_split_into_two_review_images(self):
        card = {
            "name": "Adventure Card // Adventure",
            "layout": "adventure",
            "image_uris": {"normal": "https://img.example/adventure-card.jpg"},
            "card_faces": [
                {"name": "Adventure Card", "image_uris": {"normal": "https://img.example/adventure-card.jpg"}},
                {"name": "Adventure", "image_uris": {"normal": "https://img.example/adventure-side.jpg"}},
            ],
        }
        metadata = self.eng.scryfall_printing_image_metadata(card)
        self.assertEqual(len(metadata["image_faces"]), 1)
        self.assertEqual(metadata["image_faces"][0]["side"], "Card")
        self.assertEqual(metadata["image_url"], "https://img.example/adventure-card.jpg")

    def test_etched_finish_is_distinct_and_selected_when_supported(self):
        self.assertEqual(self.eng.normalize_print_finish("nonfoil"), "normal")
        self.assertEqual(self.eng.normalize_print_finish("foil"), "foil")
        self.assertEqual(self.eng.normalize_print_finish("foil etched"), "etched")
        self.assertEqual(
            self.eng.choose_supported_print_finish("normal", ["etched"]),
            "etched",
        )
        self.assertEqual(
            self.eng.choose_supported_print_finish("etched", ["nonfoil", "foil", "etched"]),
            "etched",
        )
        self.assertEqual(self.eng.print_finish_label("etched"), "Etched Foil")

    def test_account_price_response_preserves_local_printing_finish_metadata(self):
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

    def test_missing_account_price_endpoint_does_not_use_external_fallback(self):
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

    def test_account_session_uses_synced_prices_without_legacy_price_endpoint(self):
        self.eng.SESSION_USERNAME = "alice"
        self.eng.SESSION_CSRF_TOKEN = "csrf"
        self.eng.SESSION_AUTHENTICATED = True
        self.eng.tcg_prices["555"] = {"normal": 1.25, "foil": 2.50}
        with patch.object(self.eng, "server_request", side_effect=AssertionError("account mode must not call the legacy price API")):
            self.assertEqual(
                self.eng.get_remote_prices("555"),
                {"normal": 1.25, "foil": 2.50},
            )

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

    def test_account_session_queue_replays_only_for_originating_account(self):
        self.eng.SESSION_USERNAME = "alice"
        self.eng.SESSION_CSRF_TOKEN = "csrf"
        self.eng.SESSION_AUTHENTICATED = True
        records = [
            {"server_url": self.eng.SERVER_URL, "account_username": "alice", "payload": {"scan_id": "alice-1"}},
            {"server_url": self.eng.SERVER_URL, "account_username": "bob", "payload": {"scan_id": "bob-1"}},
            {"server_url": self.eng.SERVER_URL, "account_username": None, "payload": {"scan_id": "unscoped-1"}},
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
        self.assertEqual([item["account_username"] for item in remaining], ["bob"])
        rejected = [
            json.loads(line)
            for line in Path(self.eng.REJECTED_QUEUE_FILE).read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn("unscoped-1", json.dumps(rejected))

    def test_expired_account_session_keeps_pending_scans_for_next_login(self):
        self.eng.SESSION_USERNAME = "alice"
        self.eng.SESSION_CSRF_TOKEN = "csrf"
        self.eng.SESSION_AUTHENTICATED = True
        record = {"server_url": self.eng.SERVER_URL, "account_username": "alice", "payload": {"scan_id": "pending-1"}}
        Path(self.eng.QUEUE_FILE).write_text(json.dumps(record) + "\n", encoding="utf-8")
        response = self.eng.requests.Response()
        response.status_code = 401
        error = self.eng.requests.HTTPError("session expired", response=response)
        with patch.object(self.eng, "post_remote_scan", side_effect=error):
            self.assertEqual(self.eng.flush_pending_queue(), 0)
        remaining = [json.loads(line) for line in Path(self.eng.QUEUE_FILE).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(remaining, [record])
        self.assertFalse(Path(self.eng.REJECTED_QUEUE_FILE).exists())

    def test_server_url_normalization_and_session_paths_are_isolated(self):
        self.assertEqual(
            self.eng._normalize_server_url(" HTTPS://Scanner-Test.Invalid/ "),
            "https://scanner-test.invalid",
        )
        dev_file = self.eng._session_file_for_server("http://192.168.4.27:5052")
        prod_file = self.eng._session_file_for_server("https://cards.stinkywar.com")
        self.assertNotEqual(dev_file, prod_file)
        self.assertTrue(dev_file.endswith(".json"))
        with self.assertRaises(ValueError):
            self.eng._normalize_server_url("ftp://scanner-test.invalid")

    def test_queue_records_the_originating_server(self):
        self.eng.queue_scan({"scan_id": "server-scoped-1"}, account_username="alice")
        record = json.loads(Path(self.eng.QUEUE_FILE).read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(record["server_url"], self.eng.SERVER_URL)
        self.assertEqual(record["account_username"], "alice")

    def test_pending_queue_from_another_server_is_never_replayed(self):
        record = {
            "server_url": "https://other-server.invalid",
            "account_username": "alice",
            "payload": {"scan_id": "other-server-1"},
        }
        Path(self.eng.QUEUE_FILE).write_text(json.dumps(record) + "\n", encoding="utf-8")
        with patch.object(self.eng, "post_remote_scan", side_effect=AssertionError("must not cross server boundaries")):
            self.assertEqual(self.eng.flush_pending_queue(), 0)
        remaining = [
            json.loads(line)
            for line in Path(self.eng.QUEUE_FILE).read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(remaining, [record])

    def test_printing_image_hash_scoring_uses_best_inset_distance(self):
        class FakeHash:
            def __init__(self, value):
                self.value = value

            def __sub__(self, other):
                return abs(self.value - other.value)

        hashes = [FakeHash(10), FakeHash(19), FakeHash(28)]
        cards = [
            {"id": "best", "hash": FakeHash(12)},
            {"id": "weaker", "hash": FakeHash(35)},
            {"id": "remote-only", "hash": None},
        ]
        scores = self.eng.score_printing_candidates(hashes, cards)
        self.assertEqual(scores, {"best": 2, "weaker": 7})
        
    def test_hamming_distance_matrix_matches_scalar_64_bit_popcount(self):
        scans = [0x0000000000000000, 0xFFFFFFFFFFFFFFFF, 0x0123456789ABCDEF]
        catalog = [
            0x0000000000000000,
            0x0000000000000001,
            0xFFFFFFFF00000000,
            0x0123456789ABCDEF,
            0xFEDCBA9876543210,
        ]
        distances = self.eng.hamming_distance_matrix(scans, catalog)
        expected = [
            [(scan ^ candidate).bit_count() for candidate in catalog]
            for scan in scans
        ]
        self.assertEqual(distances.tolist(), expected)

    def test_local_catalog_indexes_keep_every_printing_and_resolve_exact_set_number(self):
        entries = [
            {
                "id": f"forest-{index}",
                "name": "Forest",
                "set": "TST" if index < 500 else "ALT",
                "collector_number": str(index + 1),
            }
            for index in range(1000)
        ]
        (
            by_name, by_set, by_set_collector, sets,
            multiface, multiface_aliases, indexed,
        ) = self.eng.build_local_catalog_indexes(entries)

        self.assertEqual(len(indexed), 1000)
        self.assertEqual(len(by_name["forest"]), 1000)
        self.assertEqual(len(by_set["tst"]), 500)
        exact = by_set_collector[("alt", "750")]
        self.assertEqual([card["id"] for card in exact], ["forest-749"])
        self.assertEqual(sets, {"tst", "alt"})
        self.assertEqual(multiface, set())
        self.assertEqual(multiface_aliases, {})

        split_entry = {
            "id": "split-1",
            "name": "Fire // Ice",
            "set": "TST",
            "collector_number": "999",
        }
        split_indexes = self.eng.build_local_catalog_indexes([split_entry])
        self.assertEqual(split_indexes[5]["fire"], "Fire // Ice")
        self.assertEqual(split_indexes[5]["ice"], "Fire // Ice")

    def test_vectorized_printing_scores_match_best_scalar_inset_distance(self):
        class FakeHash:
            def __init__(self, value):
                self.value = value

            def __str__(self):
                return f"{self.value:016x}"

            def __sub__(self, other):
                return (self.value ^ other.value).bit_count()

        scans = [FakeHash(0x10), FakeHash(0x18), FakeHash(0x1F)]
        cards = [
            {"id": "best", "hash": FakeHash(0x11), "_hash_int": 0x11},
            {"id": "weaker", "hash": FakeHash(0xFF), "_hash_int": 0xFF},
        ]
        scores = self.eng.score_printing_candidates(scans, cards)
        expected = {
            card["id"]: min(
                (scan.value ^ card["_hash_int"]).bit_count() for scan in scans
            )
            for card in cards
        }
        self.assertEqual(scores, expected)

    def test_camera_backend_order_prefers_native_windows_capture_apis(self):
        with patch.object(self.eng.platform, "system", return_value="Windows"):
            backends = self.eng.camera_backend_candidates()
        self.assertEqual(
            backends,
            [
                self.eng.cv2.CAP_DSHOW,
                self.eng.cv2.CAP_MSMF,
                self.eng.cv2.CAP_ANY,
            ],
        )

    def test_camera_probe_selects_first_backend_that_delivers_a_frame(self):
        attempts = []
        engine = self.eng

        class FakeCapture:
            def __init__(self, source, backend):
                self.source = source
                self.backend = backend
                attempts.append(backend)

            def isOpened(self):
                return self.backend == engine.cv2.CAP_MSMF

            def read(self):
                return True, engine.np.zeros((4, 4, 3), dtype=engine.np.uint8)

            def getBackendName(self):
                return "Media Foundation"

            def release(self):
                pass

        with (
            patch.object(self.eng.platform, "system", return_value="Windows"),
            patch.object(self.eng.cv2, "VideoCapture", side_effect=FakeCapture),
        ):
            backend_name = self.eng.probe_camera_source(2)

        self.assertEqual(backend_name, "Media Foundation")
        self.assertEqual(
            attempts,
            [self.eng.cv2.CAP_DSHOW, self.eng.cv2.CAP_MSMF],
        )
        self.assertEqual(
            self.eng.CAMERA_BACKEND_OVERRIDES["2"], self.eng.cv2.CAP_MSMF
        )

    def test_open_camera_reuses_the_backend_that_successfully_probed(self):
        attempts = []
        engine = self.eng

        class FakeCapture:
            def __init__(self, source, backend):
                attempts.append((source, backend))
                self.backend = backend

            def isOpened(self):
                return self.backend == engine.cv2.CAP_MSMF

            def release(self):
                pass

        self.eng.CAMERA_BACKEND_OVERRIDES["3"] = self.eng.cv2.CAP_MSMF
        with (
            patch.object(self.eng.platform, "system", return_value="Windows"),
            patch.object(self.eng.cv2, "VideoCapture", side_effect=FakeCapture),
        ):
            capture = self.eng.open_camera("3")

        self.assertEqual(capture.backend, self.eng.cv2.CAP_MSMF)
        self.assertEqual(attempts[0], (3, self.eng.cv2.CAP_MSMF))

    def test_windows_data_directory_defaults_to_local_app_data(self):
        with (
            patch.object(self.eng.os, "name", "nt"),
            patch.dict(self.eng.os.environ, {"LOCALAPPDATA": "C:\\Users\\Alice\\AppData\\Local"}),
        ):
            expected = self.eng.os.path.join(
                "C:\\Users\\Alice\\AppData\\Local", "CardScanner"
            )
            self.assertEqual(self.eng._default_scanner_data_dir(), expected)

    def test_queued_validation_rejection_is_preserved_and_does_not_block_queue(self):
        payload = {"name": "Sol Ring", "is_vending": True}
        queued = {"server_url": self.eng.SERVER_URL, "account_username": "alice", "payload": payload}
        Path(self.eng.QUEUE_FILE).write_text(json.dumps(queued) + "\n", encoding="utf-8")
        with patch.object(self.eng, "post_remote_scan", side_effect=self.eng.ScannerAPIRejected("Deck conflict")):
            self.eng.flush_pending_queue()
        rejected_path = Path(self.eng.REJECTED_QUEUE_FILE)
        self.assertTrue(rejected_path.exists())
        record = json.loads(rejected_path.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(record["payload"], payload)
        self.assertIn("Deck conflict", record["error"])
        self.assertFalse(Path(self.eng.QUEUE_FILE).exists())


    def test_collector_parser_ignores_power_toughness_fractions(self):
        self.assertIsNone(self.eng.parse_collector_number(["1", "/", "1"], "1/1"))
        self.assertIsNone(self.eng.parse_collector_number(["10", "/", "10"], "10/10"))
        self.assertIsNone(self.eng.parse_collector_number(["1/1"], "Moopsy 1/1"))

    def test_collector_parser_accepts_real_set_number_fractions(self):
        self.assertEqual(
            self.eng.parse_collector_number(["207/281"], "207/281"),
            "207",
        )
        self.assertEqual(
            self.eng.parse_collector_number(["1", "/", "281"], "1 / 281"),
            "1",
        )

    def test_collector_parser_prefers_valid_number_over_power_toughness(self):
        self.assertEqual(
            self.eng.parse_collector_number(["Moopsy", "207", "1/1"], "Moopsy 207 1/1"),
            "207",
        )
        self.assertIsNone(self.eng.parse_collector_number(["1"], "1"))

    def test_partial_printing_name_queries_keep_the_recognized_candidate(self):
        candidate_name = "Black Panther, Vanguard"
        for query in ("Black", "Black Panth", "Panther", "Vanguard", "black v"):
            with self.subTest(query=query):
                self.assertTrue(
                    self.eng.printing_name_query_matches(candidate_name, query)
                )

    def test_partial_printing_name_query_does_not_keep_unrelated_candidates(self):
        self.assertFalse(
            self.eng.printing_name_query_matches(
                "Black Panther, Vanguard", "Black Lotus"
            )
        )
        self.assertFalse(
            self.eng.printing_name_query_matches("Black Panther, Vanguard", "")
        )
        self.assertFalse(
            self.eng.printing_name_query_matches("", "Black")
        )

    def test_printing_search_queries_relax_truncated_ocr_collector(self):
        queries = self.eng.build_printing_search_queries(
            "Temple of the False God",
            ocr_set_code="",
            ocr_collector_number="43",
            candidate_set_code="FIC",
            candidate_collector_number="438",
        )
        self.assertEqual(
            queries,
            [
                "Temple of the False God 43",
                "Temple of the False God FIC 438",
                "Temple of the False God FIC",
                "Temple of the False God",
            ],
        )

    def test_printing_search_queries_keep_exact_ocr_first_and_dedupe(self):
        queries = self.eng.build_printing_search_queries(
            "Forest",
            ocr_set_code="FDN",
            ocr_collector_number="290",
            candidate_set_code="FDN",
            candidate_collector_number="290",
        )
        self.assertEqual(
            queries,
            [
                "Forest FDN 290",
                "Forest FDN",
                "Forest 290",
                "Forest",
            ],
        )



    def test_debug_events_exclude_credentials_from_terminal_history_and_callback(self):
        from contextlib import redirect_stdout
        from io import StringIO

        credentials = {
            "password": "PW-FAKE-DO-NOT-LOG-8371",
            "mfa_code": "MFA-FAKE-123456",
            "recovery_code": "RECOVERY-FAKE-ABCDE-FGHIJ",
            "cookie": "COOKIE-FAKE-session-value-987654",
            "csrf_token": "CSRF-FAKE-token-abcdef123456",
            "api_key": "API-KEY-FAKE-0123456789abcdef",
            "authorization": "Bearer BEARER-FAKE-abcdefghijklmnop",
        }
        request_json = json.dumps({
            "credentials": credentials,
            "headers": {
                "Cookie": credentials["cookie"],
                "X-CSRFToken": credentials["csrf_token"],
                "X-API-Key": credentials["api_key"],
                "Authorization": credentials["authorization"],
            },
        })
        old_debug = self.eng.DEBUG_MODE
        old_callback = self.eng._DEBUG_CALLBACK
        callbacks = []
        stream = StringIO()
        try:
            self.eng._DEBUG_HISTORY.clear()
            self.eng.set_debug_mode(True, callback=callbacks.append)
            with redirect_stdout(stream):
                # An arbitrary string is not a known event and must be dropped.
                self.eng.debug_event("password=" + credentials["password"])
                # Unknown fields, including nested serialized request/response content,
                # are ignored even when attached to an otherwise valid event.
                self.eng.debug_event(
                    "http.response",
                    stage="POST /login",
                    status=401,
                    redirects=1,
                    request_body=request_json,
                    response_body=request_json,
                    authorization=credentials["authorization"],
                    cookies=credentials,
                )
                self.eng.debug_event(
                    "login.failed",
                    exception="RuntimeError",
                    error=request_json,
                )
            combined = "\n".join([
                stream.getvalue(),
                *self.eng.get_debug_history(),
                *callbacks,
            ])
            for value in credentials.values():
                self.assertNotIn(value, combined)
            self.assertNotIn('"password"', combined)
            self.assertNotIn('"Authorization"', combined)
            self.assertIn("HTTP response", combined)
            self.assertIn("status=401", combined)
            self.assertIn("Login failed", combined)
            self.assertIn("exception=RuntimeError", combined)
        finally:
            self.eng.set_debug_mode(old_debug, old_callback)

    def test_debug_response_never_reads_response_body_or_url_credentials(self):
        from contextlib import redirect_stdout
        from io import StringIO

        class FakeResponse:
            status_code = 403
            url = "https://scanner-test.invalid/login?access_token=URL-FAKE-TOKEN"
            history = [object(), object()]

            def __init__(self):
                self.json_called = False

            def json(self):
                self.json_called = True
                return {
                    "error": "password=RESPONSE-FAKE-PASSWORD",
                    "session": "RESPONSE-FAKE-COOKIE",
                }

        response = FakeResponse()
        old_debug = self.eng.DEBUG_MODE
        old_callback = self.eng._DEBUG_CALLBACK
        stream = StringIO()
        try:
            self.eng._DEBUG_HISTORY.clear()
            self.eng.set_debug_mode(True)
            with redirect_stdout(stream):
                self.eng._debug_response("POST /login", response)
            combined = "\n".join([stream.getvalue(), *self.eng.get_debug_history()])
            self.assertFalse(response.json_called)
            for value in (
                "URL-FAKE-TOKEN",
                "RESPONSE-FAKE-PASSWORD",
                "RESPONSE-FAKE-COOKIE",
            ):
                self.assertNotIn(value, combined)
            self.assertIn("status=403", combined)
            self.assertIn("redirects=2", combined)
        finally:
            self.eng.set_debug_mode(old_debug, old_callback)

    def test_api_error_details_are_returned_only_from_exact_allowlist(self):
        class FakeResponse:
            def __init__(self, payload):
                self.payload = payload

            def json(self):
                return self.payload

        safe = FakeResponse({"success": False, "error": "Deck conflict"})
        unsafe = FakeResponse({
            "success": False,
            "error": "password=API-ERROR-FAKE-SECRET-123456",
        })
        nested = FakeResponse({
            "success": False,
            "error": {"password": "NESTED-API-ERROR-SECRET"},
        })
        self.assertEqual(self.eng._safe_response_error(safe), "Deck conflict")
        self.assertIsNone(self.eng._safe_response_error(unsafe))
        self.assertIsNone(self.eng._safe_response_error(nested))

    def test_exception_diagnostics_omit_exception_text_and_keep_safe_stack_locations(self):
        payload = json.dumps({
            "password": "EXCEPTION-FAKE-PASSWORD",
            "csrf_token": "EXCEPTION-FAKE-CSRF",
            "Authorization": "Bearer EXCEPTION-FAKE-BEARER",
        })
        try:
            raise RuntimeError(payload)
        except RuntimeError as exc:
            safe_message = self.eng._safe_exception_message(exc)
            safe_traceback = self.eng._safe_exception_traceback(exc)
        combined = safe_message + "\n" + safe_traceback
        for value in (
            "EXCEPTION-FAKE-PASSWORD",
            "EXCEPTION-FAKE-CSRF",
            "EXCEPTION-FAKE-BEARER",
        ):
            self.assertNotIn(value, combined)
        self.assertIn("RuntimeError", safe_message)
        self.assertNotIn(payload, safe_traceback)
        self.assertIn("test_inventory_metadata.py", safe_traceback)

    def test_login_transport_exception_is_not_copied_to_debug_logs_or_ui_result(self):
        from contextlib import redirect_stdout
        from io import StringIO

        login_page = self.eng.requests.Response()
        login_page.status_code = 200
        login_page.url = f"{self.eng.SERVER_URL}/login"
        login_page._content = b'<meta name="csrf-token" content="SAFE-CSRF">'
        password = "PASSWORD-FAKE-MUST-NOT-BE-LOGGED"
        old_debug = self.eng.DEBUG_MODE
        old_callback = self.eng._DEBUG_CALLBACK
        callbacks = []
        stream = StringIO()
        try:
            self.eng.set_debug_mode(True, callback=callbacks.append)
            self.eng._DEBUG_HISTORY.clear()
            with (
                patch.object(self.eng.SERVER_SESSION, "get", return_value=login_page),
                patch.object(
                    self.eng.SERVER_SESSION,
                    "post",
                    side_effect=RuntimeError(f"transport error password={password}"),
                ),
                redirect_stdout(stream),
            ):
                result = self.eng.login_to_server("alice", password)
            combined = "\n".join([
                stream.getvalue(),
                *self.eng.get_debug_history(),
                *callbacks,
                result["error"],
            ])
            self.assertNotIn(password, combined)
            self.assertNotIn("password=", result["error"])
            self.assertIn("RuntimeError", result["error"])
            self.assertIn("Login failed", combined)
        finally:
            self.eng.set_debug_mode(old_debug, old_callback)


if __name__ == "__main__":
    unittest.main()
