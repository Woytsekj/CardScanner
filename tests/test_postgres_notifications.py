"""PostgreSQL tests for the notification center (#66).

They use synthetic accounts in the disposable development database only. Each
test creates its own uniquely named accounts and removes them (notifications
and preferences go with them through the foreign keys).
"""
from __future__ import annotations

import os
import unittest
from datetime import timedelta
from uuid import uuid4

import psycopg

import notifications as n
from postgres.postgres_app_db import connect_app_database

POSTGRES_ENABLED = bool(
    os.environ.get("CARD_SCANNER_POSTGRES_DSN")
    and os.environ.get("CARD_SCANNER_DATABASE_BACKEND") == "postgres"
)


def db():
    return connect_app_database(expected_database="cardscanner_dev")


@unittest.skipUnless(POSTGRES_ENABLED, "Run with CARD_SCANNER_DATABASE_BACKEND=postgres")
class NotificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from postgres.postgres_db import open_pool

        open_pool()
        import app as app_module

        if app_module.DATABASE_BACKEND != "postgres":
            raise RuntimeError("These tests require PostgreSQL app mode")
        cls.app_module = app_module
        cls._old_mfa = app_module.MFA_REQUIRED_MODE
        app_module.MFA_REQUIRED_MODE = "off"

    @classmethod
    def tearDownClass(cls):
        from postgres.postgres_db import close_pool

        cls.app_module.MFA_REQUIRED_MODE = cls._old_mfa
        close_pool()

    def setUp(self):
        a = self.app_module
        self.token = uuid4().hex[:12]
        self.password = f"Start-Password-{self.token}-xyz"
        self.boss = f"pg-note-boss-{self.token}"
        self.manager = f"pg-note-admin-{self.token}"
        self.alice = f"pg-note-alice-{self.token}"
        self.bob = f"pg-note-bob-{self.token}"
        self.vendor = f"pg-note-vendor-{self.token}"
        self.gone = f"pg-note-gone-{self.token}"
        self.ip = f"198.51.100.{int(self.token[:2], 16) % 200 + 1}"
        conn = db()
        try:
            for name, role, admin, superadmin, active, manager in (
                (self.boss, "superadmin", True, True, True, None),
                (self.manager, "admin", True, False, True, None),
                (self.alice, "user", False, False, True, self.manager),
                (self.bob, "user", False, False, True, None),
                (self.vendor, "vendor", False, False, True, None),
                (self.gone, "user", False, False, False, None),
            ):
                conn.execute(
                    "INSERT INTO app.users (username, password_hash, is_admin, role, is_superadmin, active, manager_username) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (name, a.generate_password_hash(self.password), admin, role, superadmin, active, manager),
                )
            conn.commit()
        finally:
            conn.close()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        conn = db()
        try:
            conn.execute("DELETE FROM app.login_attempts WHERE key LIKE ? OR key LIKE ?", (f"%{self.token}%", "ip:198.51.100.%"))
            conn.execute("DELETE FROM app.notifications WHERE title LIKE ?", (f"%{self.token}%",))
            conn.execute("DELETE FROM app.users WHERE username LIKE ?", (f"pg-note-%-{self.token}%",))
            conn.commit()
        finally:
            conn.close()

    # ---------------------------------------------------------------- helpers
    def allow_all(self, recipient, subject):
        return True

    def send(self, conn, who, title="Hello", event="card_sale", **kw):
        kw.setdefault("subject", who)
        kw.setdefault("authorize", self.allow_all)
        return n.notify(conn, event, who, f"{title} {self.token}", **kw)

    def client(self):
        client = self.app_module.app.test_client()
        client.environ_base["REMOTE_ADDR"] = self.ip
        return client

    def signed_in(self, name):
        client = self.client()
        client.get("/login")
        with client.session_transaction() as s:
            token = s["csrf_token"]
        client.post("/login", data={"username": name, "password": self.password, "csrf_token": token})
        return client

    def post(self, client, path, **data):
        with client.session_transaction() as s:
            token = s["csrf_token"]
        return client.post(path, data={**data, "csrf_token": token})

    def inbox(self, name, **kw):
        conn = db()
        try:
            return n.list_notifications(conn, name, **kw)
        finally:
            conn.close()

    # ---------------------------------------------------------------- schema
    def test_tables_indexes_and_constraints_exist(self):
        conn = db()
        try:
            cols = {r["column_name"] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema='app' AND table_name='notifications'").fetchall()}
            self.assertTrue({"recipient_username", "event_type", "title", "body", "link", "dedupe_key",
                             "occurrences", "read_at", "dismissed_at", "expires_at"} <= cols)
            idx = {r["indexname"] for r in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname='app' AND tablename='notifications'").fetchall()}
            self.assertTrue({"idx_notifications_inbox", "idx_notifications_unread", "uq_notifications_live_dedupe"} <= idx)
        finally:
            conn.close()

    def test_database_rejects_offsite_or_scripted_links_and_unknown_channels(self):
        for link in ("//evil.example/x", "https://evil.example", "javascript:alert(1)", "/a\\b", "/a\nb"):
            conn = db()
            try:
                with self.assertRaises(psycopg.Error, msg=link):
                    conn.execute(
                        "INSERT INTO app.notifications (recipient_username, event_type, category, title, link) "
                        "VALUES (?, 'card_sale', 'sales', 'x', ?)", (self.alice, link))
            finally:
                conn.rollback()
                conn.close()
        conn = db()
        try:
            with self.assertRaises(psycopg.Error):
                conn.execute("INSERT INTO app.notification_preferences (username, event_type, channel, enabled) "
                             "VALUES (?, 'card_sale', 'carrier_pigeon', TRUE)", (self.alice,))
        finally:
            conn.rollback()
            conn.close()

    def test_notifications_and_preferences_are_removed_with_the_account(self):
        conn = db()
        try:
            self.send(conn, self.bob)
            n.set_preferences(conn, self.bob, {("card_sale", "in_app"): False})
            conn.commit()
            conn.execute("DELETE FROM app.users WHERE username = ?", (self.bob,))
            conn.commit()
            self.assertEqual(conn.execute("SELECT count(*) AS c FROM app.notifications WHERE recipient_username=?", (self.bob,)).fetchone()["c"], 0)
            self.assertEqual(conn.execute("SELECT count(*) AS c FROM app.notification_preferences WHERE username=?", (self.bob,)).fetchone()["c"], 0)
        finally:
            conn.close()

    def test_renaming_an_account_keeps_its_notifications(self):
        conn = db()
        try:
            self.send(conn, self.bob)
            conn.commit()
            new = f"pg-note-renamed-{self.token}"
            conn.execute("UPDATE app.users SET username = ? WHERE username = ?", (new, self.bob))
            conn.commit()
            self.assertEqual(n.unread_count(conn, new), 1)
        finally:
            conn.close()

    # ---------------------------------------------------------------- emitting
    def test_notify_stores_one_unread_notification_for_the_recipient(self):
        conn = db()
        try:
            nid = self.send(conn, self.alice, body="Sold for $4", link="/vending")
            conn.commit()
            self.assertIsInstance(nid, int)
            rows, total = n.list_notifications(conn, self.alice)
            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["title"], f"Hello {self.token}")
            self.assertEqual(rows[0]["link"], "/vending")
            self.assertIsNone(rows[0]["read_at"])
            self.assertEqual(n.unread_count(conn, self.alice), 1)
            self.assertEqual(n.unread_count(conn, self.bob), 0)
        finally:
            conn.close()

    def test_programmer_errors_raise_and_do_not_store(self):
        conn = db()
        try:
            with self.assertRaises(n.NotificationError):
                n.notify(conn, "made_up_event", self.alice, "x")
            with self.assertRaises(n.NotificationError):
                n.notify(conn, "account_security", self.alice, "   ")  # empty title
            for bad in ("//evil.example", "https://evil.example", "javascript:alert(1)", "/a\\b", "no-slash"):
                with self.assertRaises(n.NotificationError, msg=bad):
                    n.notify(conn, "account_security", self.alice, f"x {self.token}", link=bad)
            with self.assertRaises(n.NotificationError):
                n.notify(conn, "server_announcement", self.alice, "x")  # must use announce()
            with self.assertRaises(n.NotificationError):
                n.notify(conn, "card_sale", self.alice, f"x {self.token}")  # needs subject + authorize
            self.assertEqual(n.unread_count(conn, self.alice), 0)
        finally:
            conn.close()

    def test_text_is_cleaned_and_capped(self):
        conn = db()
        try:
            n.notify(conn, "account_security", self.alice,
                     f"Title\x00 with\u202e tricks\r\nand lines {self.token}" + "x" * 500,
                     "Body\x07 line one\r\nline two\u2028!" + "y" * 5000)
            conn.commit()
            row = n.list_notifications(conn, self.alice)[0][0]
            self.assertLessEqual(len(row["title"]), n.MAX_TITLE)
            self.assertLessEqual(len(row["body"]), n.MAX_BODY)
            self.assertNotRegex(row["title"] + row["body"], r"[\x00\x07\u202e\u2028\r]")
            self.assertNotIn("\n", row["title"])
            self.assertIn("\n", row["body"])  # multi-line bodies keep their line breaks
        finally:
            conn.close()

    def test_unknown_or_inactive_recipient_gets_nothing(self):
        conn = db()
        try:
            self.assertIsNone(self.send(conn, self.gone))
            self.assertIsNone(self.send(conn, f"nobody-{self.token}"))
            self.assertEqual(n.unread_count(conn, self.gone), 0)
        finally:
            conn.close()

    # ---------------------------------------------------------------- authorization
    def test_collection_events_respect_the_authorize_callback(self):
        conn = db()
        try:
            seen = []

            def deny(recipient, subject):
                seen.append((recipient, subject))
                return False

            result = n.notify(conn, "price_increase", self.bob, f"Up {self.token}", subject=self.alice, authorize=deny)
            self.assertIsNone(result)
            self.assertEqual(seen, [(self.bob, self.alice)])
            self.assertEqual(n.unread_count(conn, self.bob), 0)
        finally:
            conn.close()

    def test_app_authorization_self_manager_superadmin_only(self):
        a = self.app_module
        # alice is managed by self.manager; bob has no manager.
        self.assertTrue(a._notify_authorize(self.alice, self.alice))
        self.assertTrue(a._notify_authorize(self.manager, self.alice))
        self.assertTrue(a._notify_authorize(self.boss, self.alice))
        self.assertFalse(a._notify_authorize(self.bob, self.alice))
        self.assertFalse(a._notify_authorize(self.vendor, self.alice))
        self.assertFalse(a._notify_authorize(self.manager, self.bob))   # not their account

    def test_emit_notification_applies_that_authorization(self):
        a = self.app_module
        ids = {
            who: a.emit_notification("price_decrease", who, f"Down {self.token}", subject=self.alice, dedupe_key=f"k-{self.token}")
            for who in (self.alice, self.manager, self.boss, self.bob, self.vendor)
        }
        self.assertIsNotNone(ids[self.alice])
        self.assertIsNotNone(ids[self.manager])
        self.assertIsNotNone(ids[self.boss])
        self.assertIsNone(ids[self.bob])
        self.assertIsNone(ids[self.vendor])

    def test_emit_notification_never_raises(self):
        a = self.app_module
        self.assertIsNone(a.emit_notification("not_an_event", self.alice, "x"))
        self.assertIsNone(a.emit_notification("card_sale", self.alice, "x"))  # missing subject

    def test_account_events_are_only_about_the_recipient(self):
        conn = db()
        try:
            n.notify(conn, "account_security", self.alice, f"Password changed {self.token}", subject=self.bob)
            conn.commit()
            row = conn.execute("SELECT subject_username FROM app.notifications WHERE recipient_username=? AND title LIKE ?",
                               (self.alice, f"%{self.token}%")).fetchone()
            self.assertEqual(row["subject_username"], self.alice)
        finally:
            conn.close()

    # ---------------------------------------------------------------- preferences
    def test_defaults_then_user_choice_then_reset(self):
        conn = db()
        try:
            prefs = n.get_preferences(conn, self.alice)
            self.assertTrue(prefs["card_sale"]["in_app"])
            self.assertFalse(prefs["card_sale"]["email"])
            self.assertFalse(prefs["card_sale"]["webhook"])
            n.set_preferences(conn, self.alice, {("card_sale", "in_app"): False, ("price_increase", "in_app"): True})
            conn.commit()
            self.assertIsNone(self.send(conn, self.alice, event="card_sale"))
            self.assertIsNotNone(self.send(conn, self.alice, event="price_increase"))
            n.set_preferences(conn, self.alice, {("card_sale", "in_app"): True})
            conn.commit()
            self.assertIsNotNone(self.send(conn, self.alice, event="card_sale"))
        finally:
            conn.close()

    def test_increases_and_decreases_are_independent_events(self):
        conn = db()
        try:
            n.set_preferences(conn, self.alice, {("price_increase", "in_app"): True, ("price_decrease", "in_app"): False})
            conn.commit()
            self.assertIsNotNone(self.send(conn, self.alice, event="price_increase"))
            self.assertIsNone(self.send(conn, self.alice, event="price_decrease"))
            prefs = n.get_preferences(conn, self.alice)
            self.assertTrue(prefs["price_increase"]["in_app"])
            self.assertFalse(prefs["price_decrease"]["in_app"])
        finally:
            conn.close()

    def test_channels_are_stored_separately(self):
        conn = db()
        try:
            n.set_preferences(conn, self.alice, {("card_sale", "email"): True})
            conn.commit()
            prefs = n.get_preferences(conn, self.alice)["card_sale"]
            self.assertEqual(prefs, {"in_app": True, "email": True, "webhook": False})
        finally:
            conn.close()

    def test_security_notices_cannot_be_switched_off(self):
        conn = db()
        try:
            written = n.set_preferences(conn, self.alice, {("account_security", "in_app"): False})
            conn.commit()
            self.assertEqual(written, 0)
            self.assertTrue(n.get_preferences(conn, self.alice)["account_security"]["in_app"])
            self.assertIsNotNone(n.notify(conn, "account_security", self.alice, f"Changed {self.token}"))
        finally:
            conn.close()

    def test_one_users_choices_do_not_affect_another(self):
        conn = db()
        try:
            n.set_preferences(conn, self.alice, {("card_sale", "in_app"): False})
            conn.commit()
            self.assertIsNone(self.send(conn, self.alice))
            self.assertIsNotNone(self.send(conn, self.bob))
        finally:
            conn.close()

    def test_unknown_event_or_channel_in_preferences_is_rejected(self):
        conn = db()
        try:
            with self.assertRaises(n.NotificationError):
                n.set_preferences(conn, self.alice, {("nope", "in_app"): True})
            with self.assertRaises(n.NotificationError):
                n.set_preferences(conn, self.alice, {("card_sale", "fax"): True})
        finally:
            conn.rollback()
            conn.close()

    # ---------------------------------------------------------------- grouping
    def test_repeated_events_with_one_key_are_grouped_and_resurface(self):
        conn = db()
        try:
            first = self.send(conn, self.alice, dedupe_key=f"price:{self.token}")
            n.mark_read(conn, self.alice, first)
            conn.commit()
            self.assertEqual(n.unread_count(conn, self.alice), 0)
            second = self.send(conn, self.alice, title="Again", dedupe_key=f"price:{self.token}")
            conn.commit()
            self.assertEqual(first, second)
            rows, total = n.list_notifications(conn, self.alice)
            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["occurrences"], 2)
            self.assertEqual(rows[0]["title"], f"Again {self.token}")
            self.assertIsNone(rows[0]["read_at"])  # grouped event is new again
        finally:
            conn.close()

    def test_same_key_for_different_recipients_is_not_shared(self):
        conn = db()
        try:
            a = self.send(conn, self.alice, dedupe_key=f"k:{self.token}")
            b = self.send(conn, self.bob, dedupe_key=f"k:{self.token}")
            self.assertNotEqual(a, b)
            self.assertEqual(n.list_notifications(conn, self.alice)[0][0]["occurrences"], 1)
        finally:
            conn.close()

    def test_a_dismissed_notification_is_not_reused_by_a_later_event(self):
        conn = db()
        try:
            first = self.send(conn, self.alice, dedupe_key=f"k:{self.token}")
            n.dismiss(conn, self.alice, first)
            second = self.send(conn, self.alice, dedupe_key=f"k:{self.token}")
            conn.commit()
            self.assertNotEqual(first, second)
            self.assertEqual(n.list_notifications(conn, self.alice)[1], 1)
        finally:
            conn.close()

    # ---------------------------------------------------------------- isolation
    def test_one_user_cannot_read_dismiss_or_mark_anothers_notifications(self):
        conn = db()
        try:
            mine = self.send(conn, self.alice)
            conn.commit()
            self.assertFalse(n.mark_read(conn, self.bob, mine))
            self.assertFalse(n.dismiss(conn, self.bob, mine))
            self.assertEqual(n.mark_all_read(conn, self.bob), 0)
            conn.commit()
            rows, total = n.list_notifications(conn, self.alice)
            self.assertEqual(total, 1)
            self.assertIsNone(rows[0]["read_at"])
            self.assertEqual(n.list_notifications(conn, self.bob)[1], 0)
        finally:
            conn.close()

    def test_read_dismiss_and_read_all(self):
        conn = db()
        try:
            ids = [self.send(conn, self.alice, title=f"n{i}") for i in range(3)]
            conn.commit()
            self.assertEqual(n.unread_count(conn, self.alice), 3)
            self.assertTrue(n.mark_read(conn, self.alice, ids[0]))
            self.assertEqual(n.unread_count(conn, self.alice), 2)
            self.assertTrue(n.dismiss(conn, self.alice, ids[1]))
            self.assertFalse(n.dismiss(conn, self.alice, ids[1]))
            self.assertFalse(n.mark_read(conn, self.alice, ids[1]))  # dismissed ones are gone
            self.assertEqual(n.unread_count(conn, self.alice), 1)
            self.assertEqual(n.mark_all_read(conn, self.alice), 1)
            self.assertEqual(n.unread_count(conn, self.alice), 0)
            self.assertEqual(n.list_notifications(conn, self.alice)[1], 2)
            self.assertEqual(n.list_notifications(conn, self.alice, unread_only=True)[1], 0)
        finally:
            conn.close()

    def test_filters_and_paging(self):
        conn = db()
        try:
            for i in range(5):
                self.send(conn, self.alice, title=f"sale{i}", event="card_sale")
            self.send(conn, self.alice, title="up", event="price_increase")
            conn.commit()
            self.assertEqual(n.list_notifications(conn, self.alice, event="price_increase")[1], 1)
            self.assertEqual(n.list_notifications(conn, self.alice, category="sales")[1], 5)
            rows, total = n.list_notifications(conn, self.alice, limit=2, offset=4)
            self.assertEqual((len(rows), total), (2, 6))
            rows, _ = n.list_notifications(conn, self.alice, limit=10_000)
            self.assertLessEqual(len(rows), n.MAX_PAGE_SIZE)
        finally:
            conn.close()

    # ---------------------------------------------------------------- expiry and cleanup
    def test_expired_notifications_are_hidden_and_not_counted(self):
        conn = db()
        try:
            self.send(conn, self.alice, expires_in=timedelta(days=1))
            self.send(conn, self.alice, title="old")
            conn.execute("UPDATE app.notifications SET expires_at = now() - interval '1 minute' WHERE title = ?",
                         (f"old {self.token}",))
            conn.commit()
            self.assertEqual(n.unread_count(conn, self.alice), 1)
            self.assertEqual(n.list_notifications(conn, self.alice)[1], 1)
        finally:
            conn.close()

    def test_prune_removes_expired_and_old_handled_but_keeps_unread(self):
        conn = db()
        try:
            unread_old = self.send(conn, self.alice, title="unread-old")
            read_old = self.send(conn, self.alice, title="read-old")
            read_new = self.send(conn, self.alice, title="read-new")
            expired = self.send(conn, self.alice, title="expired")
            n.mark_read(conn, self.alice, read_old)
            n.mark_read(conn, self.alice, read_new)
            conn.execute("UPDATE app.notifications SET updated_at = now() - interval '200 days' WHERE id IN (?, ?)", (unread_old, read_old))
            conn.execute("UPDATE app.notifications SET expires_at = now() - interval '1 day' WHERE id = ?", (expired,))
            conn.commit()
            self.assertEqual(n.prune(conn, 90), 2)
            conn.commit()
            left = {r["id"] for r in conn.execute("SELECT id FROM app.notifications WHERE recipient_username = ?", (self.alice,)).fetchall()}
            self.assertEqual(left, {unread_old, read_new})
            self.assertEqual(n.prune(conn, 0), 0)
        finally:
            conn.close()

    # ---------------------------------------------------------------- announcements
    def test_announcement_reaches_active_accounts_who_have_not_opted_out(self):
        conn = db()
        try:
            n.set_preferences(conn, self.bob, {("server_announcement", "in_app"): False})
            conn.commit()
            count = n.announce(conn, f"Maintenance {self.token}", "Tonight at 9.")
            conn.commit()
            self.assertGreaterEqual(count, 4)
            for who in (self.alice, self.boss, self.manager, self.vendor):
                rows, _ = n.list_notifications(conn, who)
                self.assertEqual([r["event_type"] for r in rows], ["server_announcement"], who)
                self.assertEqual(rows[0]["category"], "server")
            self.assertEqual(n.list_notifications(conn, self.bob)[1], 0)   # opted out
            self.assertEqual(n.list_notifications(conn, self.gone)[1], 0)  # inactive
        finally:
            conn.close()

    def test_announcement_validation(self):
        conn = db()
        try:
            with self.assertRaises(n.NotificationError):
                n.announce(conn, "   ")
            with self.assertRaises(n.NotificationError):
                n.announce(conn, f"x {self.token}", link="https://evil.example")
        finally:
            conn.rollback()
            conn.close()

    # ---------------------------------------------------------------- routes
    def test_unread_count_and_list_api_are_scoped_to_the_signed_in_user(self):
        conn = db()
        try:
            self.send(conn, self.alice, title="mine")
            self.send(conn, self.bob, title="theirs")
            conn.commit()
        finally:
            conn.close()
        client = self.signed_in(self.alice)
        self.assertEqual(client.get("/api/notifications/unread-count").get_json(), {"success": True, "unread": 1})
        data = client.get("/api/notifications").get_json()
        self.assertEqual([x["title"] for x in data["notifications"]], [f"mine {self.token}"])
        self.assertEqual(data["unread"], 1)
        self.assertEqual(client.get("/api/notifications?limit=abc").status_code, 400)

    def test_signed_out_requests_are_refused(self):
        client = self.client()
        self.assertEqual(client.get("/api/notifications/unread-count").status_code, 401)
        self.assertEqual(client.get("/api/notifications").status_code, 401)
        self.assertEqual(client.get("/notifications").status_code, 302)

    def test_mark_read_and_dismiss_through_the_page_forms(self):
        conn = db()
        try:
            first = self.send(conn, self.alice, title="first")
            second = self.send(conn, self.alice, title="second")
            theirs = self.send(conn, self.bob, title="theirs")
            conn.commit()
        finally:
            conn.close()
        client = self.signed_in(self.alice)
        self.assertEqual(self.post(client, f"/notifications/{first}/read").status_code, 302)
        self.assertEqual(client.get("/api/notifications/unread-count").get_json()["unread"], 1)
        self.assertEqual(self.post(client, f"/notifications/{second}/dismiss").status_code, 302)
        self.assertEqual(client.get("/api/notifications").get_json()["total"], 1)
        # Someone else's id behaves exactly like a missing one and changes nothing.
        response = self.post(client, f"/notifications/{theirs}/dismiss")
        self.assertEqual(response.status_code, 302)
        self.assertIn("no+longer+available", response.headers["Location"].replace("%20", "+"))
        self.assertEqual(self.signed_in(self.bob).get("/api/notifications").get_json()["total"], 1)
        self.assertEqual(self.post(client, "/notifications/read-all").status_code, 302)

    def test_write_routes_require_csrf(self):
        conn = db()
        try:
            nid = self.send(conn, self.alice)
            conn.commit()
        finally:
            conn.close()
        client = self.signed_in(self.alice)
        for path in (f"/notifications/{nid}/read", f"/notifications/{nid}/dismiss", "/notifications/read-all",
                     "/account/notification-preferences", "/admin/announcements"):
            self.assertEqual(client.post(path, data={}).status_code, 400, path)
        self.assertEqual(client.get("/api/notifications/unread-count").get_json()["unread"], 1)

    def test_notification_page_renders_and_escapes_content(self):
        conn = db()
        try:
            self.send(conn, self.alice, title='<script>alert(1)</script>', body='<img src=x onerror=alert(1)>', link="/vending")
            conn.commit()
        finally:
            conn.close()
        html = self.signed_in(self.alice).get("/notifications").get_data(as_text=True)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertNotIn("<img src=x", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn('href="/vending"', html)
        self.assertIn("What you want to hear about", html)
        self.assertIn('id="notifyBadge"', html)

    def test_page_shows_only_the_signed_in_users_notifications(self):
        conn = db()
        try:
            self.send(conn, self.alice, title="alice-private")
            self.send(conn, self.bob, title="bob-private")
            conn.commit()
        finally:
            conn.close()
        html = self.signed_in(self.alice).get("/notifications").get_data(as_text=True)
        self.assertIn("alice-private", html)
        self.assertNotIn("bob-private", html)

    def test_preferences_form_saves_choices_and_ignores_forged_channels(self):
        client = self.signed_in(self.alice)
        response = self.post(client, "/account/notification-preferences",
                             pref__card_sale__in_app="1",
                             pref__price_decrease__in_app="1",
                             pref__card_sale__email="1",        # not available yet: must be ignored
                             pref__account_security__in_app="")
        self.assertEqual(response.status_code, 302)
        conn = db()
        try:
            prefs = n.get_preferences(conn, self.alice)
            self.assertTrue(prefs["card_sale"]["in_app"])
            self.assertTrue(prefs["price_decrease"]["in_app"])
            self.assertFalse(prefs["price_increase"]["in_app"])      # unchecked box = off
            self.assertFalse(prefs["server_announcement"]["in_app"])
            self.assertFalse(prefs["card_sale"]["email"])             # forged field ignored
            self.assertTrue(prefs["account_security"]["in_app"])      # mandatory
        finally:
            conn.close()

    def test_vendor_can_use_the_notification_center(self):
        conn = db()
        try:
            self.send(conn, self.vendor)
            conn.commit()
        finally:
            conn.close()
        client = self.signed_in(self.vendor)
        self.assertEqual(client.get("/notifications").status_code, 200)
        self.assertEqual(client.get("/api/notifications/unread-count").get_json()["unread"], 1)

    def test_only_superadmins_can_send_announcements(self):
        for who in (self.manager, self.alice, self.vendor):
            client = self.signed_in(who)
            response = self.post(client, "/admin/announcements", title=f"Nope {self.token}", body="x")
            self.assertEqual(response.status_code, 403, who)
        conn = db()
        try:
            self.assertEqual(conn.execute("SELECT count(*) AS c FROM app.notifications WHERE title LIKE ?",
                                          (f"Nope {self.token}%",)).fetchone()["c"], 0)
        finally:
            conn.close()

    def test_superadmin_announcement_is_delivered_and_audited(self):
        boss = self.signed_in(self.boss)
        html = boss.get("/notifications").get_data(as_text=True)
        self.assertIn("Send a server-wide announcement", html)
        self.assertNotIn("Send a server-wide announcement", self.signed_in(self.alice).get("/notifications").get_data(as_text=True))
        response = self.post(boss, "/admin/announcements", title=f"Hello all {self.token}", body="Line one\nLine two", expires_days="7")
        self.assertEqual(response.status_code, 302)
        data = self.signed_in(self.alice).get("/api/notifications").get_json()
        self.assertEqual([x["title"] for x in data["notifications"]], [f"Hello all {self.token}"])
        self.assertEqual(data["notifications"][0]["category"], "server")
        conn = db()
        try:
            row = conn.execute("SELECT actor_username, details FROM app.audit_log WHERE event_type='announcement_created' "
                               "AND actor_username = ? ORDER BY id DESC LIMIT 1", (self.boss,)).fetchone()
            self.assertIsNotNone(row)
            self.assertIn("recipients", row["details"])
            self.assertNotIn("Line one", row["details"])  # the message itself is not copied into the audit log
        finally:
            conn.close()

    def test_announcement_input_is_validated(self):
        boss = self.signed_in(self.boss)
        for fields in ({"title": "   "}, {"title": f"x {self.token}", "expires_days": "0"},
                       {"title": f"x {self.token}", "expires_days": "9999"}, {"title": f"x {self.token}", "expires_days": "abc"}):
            self.assertEqual(self.post(boss, "/admin/announcements", **fields).status_code, 302)
        self.assertEqual(self.signed_in(self.alice).get("/api/notifications").get_json()["total"], 0)

    def test_header_bell_is_shown_when_signed_in(self):
        html = self.signed_in(self.alice).get("/preferences").get_data(as_text=True)
        self.assertIn('id="notifyLink"', html)
        self.assertIn("/api/notifications/unread-count", html)


if __name__ == "__main__":
    unittest.main()
