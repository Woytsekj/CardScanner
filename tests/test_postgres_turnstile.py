"""PostgreSQL-mode tests for the Turnstile sign-in check (#109).

Production runs on PostgreSQL, so the sign-in flow, the audit record and the
Content-Security-Policy are checked here as well as in test_turnstile.py.
Siteverify is always mocked; no network is used. Synthetic accounts only.
"""
from __future__ import annotations

import os
import unittest
from unittest import mock
from uuid import uuid4

import requests

import turnstile
from postgres.postgres_app_db import connect_app_database

POSTGRES_ENABLED = bool(
    os.environ.get("CARD_SCANNER_POSTGRES_DSN")
    and os.environ.get("CARD_SCANNER_DATABASE_BACKEND") == "postgres"
)
SECRET = "0x-test-secret-do-not-leak"


def db():
    return connect_app_database(expected_database="cardscanner_dev")


def siteverify(body=None, exc=None):
    response = mock.Mock()
    response.status_code = 200
    response.json.return_value = body
    return mock.Mock(side_effect=exc) if exc else mock.Mock(return_value=response)


@unittest.skipUnless(POSTGRES_ENABLED, "Run with CARD_SCANNER_DATABASE_BACKEND=postgres")
class PostgreSQLTurnstileTests(unittest.TestCase):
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
        self.token = uuid4().hex[:12]
        self.password = f"Start-Password-{self.token}-xyz"
        self.name = f"pg-turn-user-{self.token}"
        self.ip = f"198.51.100.{int(self.token[:2], 16) % 200 + 1}"
        conn = db()
        try:
            conn.execute(
                "INSERT INTO app.users (username, password_hash, is_admin, role, is_superadmin, active) "
                "VALUES (?, ?, FALSE, 'user', FALSE, TRUE)",
                (self.name, self.app_module.generate_password_hash(self.password)),
            )
            conn.commit()
        finally:
            conn.close()
        self.addCleanup(self._cleanup)
        self.enabled = turnstile.Config(True, "0xSITEKEY", SECRET, frozenset({"localhost"}), 5.0)
        self.good = {"success": True, "hostname": "localhost", "action": "login"}

    def _cleanup(self):
        conn = db()
        try:
            conn.execute("DELETE FROM app.login_attempts WHERE key LIKE ? OR key LIKE ?", (f"%{self.token}%", "ip:198.51.100.%"))
            conn.execute("DELETE FROM app.users WHERE username = ?", (self.name,))
            conn.commit()
        finally:
            conn.close()

    # ---------------------------------------------------------------- helpers
    def client(self):
        client = self.app_module.app.test_client()
        client.environ_base["REMOTE_ADDR"] = self.ip
        return client

    def csrf(self, client):
        client.get("/login")
        with client.session_transaction() as s:
            return s["csrf_token"]

    def attempt(self, client, *, password=None, widget_token=None):
        data = {"username": self.name, "password": self.password if password is None else password,
                "csrf_token": self.csrf(client)}
        if widget_token is not None:
            data[turnstile.FORM_FIELD] = widget_token
        return client.post("/login", data=data)

    def signed_in(self, client) -> bool:
        return client.get("/preferences").status_code == 200

    def audit(self, event):
        conn = db()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT outcome, target_username, details FROM app.audit_log WHERE event_type = ? "
                "AND (target_username = ? OR target_username LIKE ?) ORDER BY id DESC LIMIT 5",
                (event, self.name, "unknown:%")).fetchall()]
        finally:
            conn.close()

    def failed_attempts(self):
        conn = db()
        try:
            return conn.execute("SELECT count(*) AS c FROM app.login_attempts WHERE key LIKE ?", (f"%{self.token}%",)).fetchone()["c"]
        finally:
            conn.close()

    def enable(self, post):
        return mock.patch.multiple(
            "turnstile", _post=post
        ), mock.patch.object(self.app_module, "TURNSTILE_CONFIG", self.enabled)

    # ---------------------------------------------------------------- tests
    def test_disabled_by_default_and_sign_in_needs_no_token(self):
        self.assertFalse(self.app_module.TURNSTILE_CONFIG.enabled)
        client = self.client()
        self.assertEqual(self.attempt(client).status_code, 302)
        self.assertTrue(self.signed_in(client))

    def test_enabled_without_a_token_is_refused_audited_and_not_counted_as_a_password_failure(self):
        post = siteverify(self.good)
        patches = self.enable(post)
        with patches[0], patches[1]:
            client = self.client()
            response = self.attempt(client)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/login", response.headers["Location"])
            self.assertFalse(self.signed_in(client))
            post.assert_not_called()  # no token means Cloudflare is not even asked
            events = self.audit("login_captcha_failed")
            self.assertTrue(events and events[0]["outcome"] == "denied")
            self.assertIn("missing_token", events[0]["details"])
            self.assertEqual(self.failed_attempts(), 0)

    def test_a_valid_token_and_password_sign_in_and_the_secret_is_sent_only_to_cloudflare(self):
        post = siteverify(self.good)
        patches = self.enable(post)
        with patches[0], patches[1]:
            client = self.client()
            response = self.attempt(client, widget_token=f"tok-{self.token}-ok")
            self.assertEqual(response.status_code, 302)
            self.assertTrue(self.signed_in(client))
            url, payload, _timeout = post.call_args[0]
            self.assertEqual(url, turnstile.SITEVERIFY_URL)
            self.assertEqual(payload["secret"], SECRET)
            self.assertEqual(payload["response"], f"tok-{self.token}-ok")
            html = client.get("/login").get_data(as_text=True) + self.client().get("/login").get_data(as_text=True)
            self.assertNotIn(SECRET, html)

    def test_a_valid_token_does_not_help_a_wrong_password_and_the_failure_is_counted(self):
        patches = self.enable(siteverify(self.good))
        with patches[0], patches[1]:
            client = self.client()
            self.attempt(client, password="definitely wrong password", widget_token=f"tok-{self.token}-wrong")
            self.assertFalse(self.signed_in(client))
            self.assertGreaterEqual(self.failed_attempts(), 1)
            self.assertTrue(self.audit("login_failure"))

    def test_a_token_cannot_be_used_twice(self):
        patches = self.enable(siteverify(self.good))
        with patches[0], patches[1]:
            first = self.client()
            self.attempt(first, widget_token=f"tok-{self.token}-once")
            self.assertTrue(self.signed_in(first))
            second = self.client()
            self.attempt(second, widget_token=f"tok-{self.token}-once")
            self.assertFalse(self.signed_in(second))
            self.assertIn("replayed_token", self.audit("login_captcha_failed")[0]["details"])

    def test_provider_outage_and_rejection_fail_closed(self):
        for label, post in (
            ("outage", siteverify(exc=requests.ConnectionError("network down"))),
            ("rejected", siteverify({"success": False, "error-codes": ["invalid-input-response"]})),
            ("wrong hostname", siteverify({"success": True, "hostname": "evil.example", "action": "login"})),
            ("wrong action", siteverify({"success": True, "hostname": "localhost", "action": "other"})),
        ):
            patches = self.enable(post)
            with patches[0], patches[1]:
                client = self.client()
                self.attempt(client, widget_token=f"tok-{self.token}-{label.replace(' ', '')}")
                self.assertFalse(self.signed_in(client), label)

    def test_content_security_policy_allows_cloudflare_only_on_the_sign_in_page_when_enabled(self):
        def csp(client, path):
            return client.get(path).headers["Content-Security-Policy"]

        off = csp(self.client(), "/login")
        self.assertNotIn("cloudflare", off)
        self.assertIn("frame-src 'none'", off)

        patches = self.enable(siteverify(self.good))
        with patches[0], patches[1]:
            on = csp(self.client(), "/login")
            directives = {d.split()[0]: d.split()[1:] for d in on.split("; ")}
            self.assertIn("https://challenges.cloudflare.com", directives["script-src"])
            self.assertIn("frame-src https://challenges.cloudflare.com", on)
            self.assertIn("connect-src 'self' https://challenges.cloudflare.com", on)
            html = self.client().get("/login").get_data(as_text=True)
            self.assertIn('data-sitekey="0xSITEKEY"', html)
            self.assertIn('data-action="login"', html)

            signed = self.client()
            self.attempt(signed, widget_token=f"tok-{self.token}-csp")
            self.assertTrue(self.signed_in(signed))
            inside = csp(signed, "/preferences")
            self.assertNotIn("cloudflare", inside)
            self.assertIn("frame-src 'none'", inside)


if __name__ == "__main__":
    unittest.main()
