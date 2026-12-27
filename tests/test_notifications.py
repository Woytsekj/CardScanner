"""Notification service tests that need no database (#66).

The PostgreSQL behaviour is covered in test_postgres_notifications.py. This
file checks the pure parts (text cleaning, link rules, the event registry and
form parsing) and that SQLite mode refuses the feature explicitly.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

_IMPORT_DATA_DIR = tempfile.mkdtemp(prefix="cardscanner-notify-test-import-")
os.environ.setdefault("DATA_DIR", _IMPORT_DATA_DIR)
os.environ["REQUIRE_LOGIN"] = "1"
os.environ["SESSION_SECRET"] = "unit-test-session-secret-0123456789-this-is-not-production"
os.environ.setdefault("ADMIN_USERNAME", "ci-admin")
os.environ.setdefault("ADMIN_PASSWORD", "unit-test-admin-password-0123456789")
os.environ["TRUSTED_HOSTS"] = "localhost,127.0.0.1"
os.environ["LOCAL_HOSTS"] = "localhost,127.0.0.1"
os.environ["PUBLIC_HOSTNAME"] = "localhost"
os.environ["PUBLIC_HTTPS"] = "0"

import notifications as n  # noqa: E402


class CleaningTests(unittest.TestCase):
    def test_clean_text_removes_control_and_bidi_characters_and_caps_length(self):
        dirty = "a\x00b\u202ec\u2028d\x07e" + "z" * 500
        out = n.clean_text(dirty, 50)
        self.assertEqual(len(out), 50)
        self.assertNotRegex(out, r"[\x00\x07\u202e\u2028]")

    def test_single_line_text_has_no_line_breaks_but_multiline_keeps_them(self):
        self.assertEqual(n.clean_text("one\r\ntwo\nthree", 100), "one two three")
        self.assertEqual(n.clean_text("one\r\ntwo\nthree", 100, multiline=True), "one\ntwo\nthree")

    def test_links_must_be_same_site_paths(self):
        self.assertIsNone(n.clean_link(None))
        self.assertIsNone(n.clean_link(""))
        self.assertEqual(n.clean_link("/decks/3?x=1#top"), "/decks/3?x=1#top")
        for bad in ("//evil.example", "https://evil.example", "http://x", "javascript:alert(1)", "data:text/html,x",
                    "relative/path", "/a\\b", "/a\nb", "/a\x00b", "/" + "x" * 600):
            with self.assertRaises(n.NotificationError, msg=bad):
                n.clean_link(bad)


class RegistryTests(unittest.TestCase):
    def test_every_event_has_a_known_category_scope_and_channels(self):
        for key, event in n.EVENTS.items():
            self.assertEqual(key, event.key)
            self.assertIn(event.category, n.CATEGORY_LABELS, key)
            self.assertIn(event.scope, {"server", "collection", "account"}, key)
            self.assertTrue(set(event.default_channels) <= set(n.CHANNELS), key)
            self.assertTrue(set(event.mandatory_channels) <= set(n.CHANNELS), key)
            self.assertRegex(key, r"^[a-z][a-z0-9_]{0,59}$")  # matches the database constraint

    def test_price_increases_and_decreases_are_separate_event_types(self):
        self.assertIn("price_increase", n.EVENTS)
        self.assertIn("price_decrease", n.EVENTS)
        self.assertNotIn("price_change", n.EVENTS)

    def test_security_notices_are_mandatory_and_collection_events_need_a_subject(self):
        self.assertIn("in_app", n.EVENTS["account_security"].mandatory_channels)
        self.assertEqual(n.EVENTS["card_sale"].scope, "collection")

    def test_unknown_event_type_is_rejected(self):
        with self.assertRaises(n.NotificationError):
            n.event_type("made_up")

    def test_only_in_app_delivers_today(self):
        self.assertEqual(n.AVAILABLE_CHANNELS, {"in_app"})


class PreferenceFormTests(unittest.TestCase):
    def test_checked_boxes_are_on_and_missing_ones_off(self):
        choices = n.parse_preference_form({"pref__card_sale__in_app": "1"})
        self.assertTrue(choices[("card_sale", "in_app")])
        self.assertFalse(choices[("price_increase", "in_app")])

    def test_channels_that_cannot_deliver_yet_and_mandatory_ones_are_never_read(self):
        choices = n.parse_preference_form({
            "pref__card_sale__email": "1", "pref__card_sale__webhook": "1",
            "pref__account_security__in_app": "",
        })
        self.assertFalse(any(channel != "in_app" for _event, channel in choices))
        self.assertNotIn(("account_security", "in_app"), choices)


class SQLiteModeTests(unittest.TestCase):
    """The default SQLite deployment must say so, not pretend notifications work."""

    @classmethod
    def setUpClass(cls):
        import app as app_module

        cls.app_module = app_module

    def test_notification_routes_refuse_clearly_outside_postgres_mode(self):
        a = self.app_module
        if a.DATABASE_BACKEND == "postgres":
            self.skipTest("SQLite-mode test")
        self.assertFalse(a._notifications_enabled())
        fake_user = {"username": "someone", "role": "user", "is_admin": 0, "is_superadmin": 0}
        with mock.patch.object(a, "current_user", return_value=fake_user):
            client = a.app.test_client()
            response = client.get("/api/notifications/unread-count")
            self.assertEqual(response.status_code, 503)
            self.assertIn("PostgreSQL", response.get_json()["error"])
            page = client.get("/notifications")
            self.assertEqual(page.status_code, 302)
            self.assertIn("/preferences", page.headers["Location"])

    def test_emitting_is_a_quiet_no_op_outside_postgres_mode(self):
        a = self.app_module
        if a.DATABASE_BACKEND == "postgres":
            self.skipTest("SQLite-mode test")
        self.assertIsNone(a.emit_notification("account_security", "someone", "Hello"))


if __name__ == "__main__":
    unittest.main()
