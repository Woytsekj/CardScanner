"""PostgreSQL regression tests for password verification, session revocation,
session lifetime and login throttling (#77).

They use synthetic accounts in the disposable development database only.
"""
from __future__ import annotations

import os
import re
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from postgres.postgres_app_db import connect_app_database

import mfa

POSTGRES_ENABLED = bool(
    os.environ.get("CARD_SCANNER_POSTGRES_DSN")
    and os.environ.get("CARD_SCANNER_DATABASE_BACKEND") == "postgres"
)

HOUR = 3600


@unittest.skipUnless(POSTGRES_ENABLED, "Run with CARD_SCANNER_DATABASE_BACKEND=postgres")
class PostgreSQLSessionSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from postgres.postgres_db import open_pool

        open_pool()
        import app as app_module

        if app_module.DATABASE_BACKEND != "postgres":
            raise RuntimeError("These tests require PostgreSQL app mode")
        cls.app_module = app_module
        # Sign-in is exercised with a password only; two-step login has its own tests.
        cls._old_mfa_mode = app_module.MFA_REQUIRED_MODE
        app_module.MFA_REQUIRED_MODE = "off"

    @classmethod
    def tearDownClass(cls):
        from postgres.postgres_db import close_pool

        cls.app_module.MFA_REQUIRED_MODE = cls._old_mfa_mode
        close_pool()

    # ------------------------------------------------------------------ fixtures
    def setUp(self):
        a = self.app_module
        self.token = uuid4().hex
        self.password = f"Start-Password-{self.token}"
        self.boss = f"pg-sess-boss-{self.token}"
        self.member = f"pg-sess-user-{self.token}"
        base = int(self.token[:2], 16) % 200 + 1
        self.ips = [f"198.51.100.{base + i}" for i in range(0, 6)]
        self.clock = [1_800_000_000.0]
        patcher = patch.object(a, "_session_now", lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)

        conn = connect_app_database(expected_database="cardscanner_dev")
        try:
            for name, role, admin, superadmin in (
                (self.boss, "superadmin", True, True),
                (self.member, "user", False, False),
            ):
                conn.execute(
                    """
                    INSERT INTO app.users
                        (username, password_hash, is_admin, role, is_superadmin, active)
                    VALUES (?, ?, ?, ?, ?, TRUE)
                    """,
                    (name, a.generate_password_hash(self.password), admin, role, superadmin),
                )
            conn.commit()
        finally:
            conn.close()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        conn = connect_app_database(expected_database="cardscanner_dev")
        try:
            conn.execute("DELETE FROM app.login_attempts WHERE key LIKE ? OR key LIKE ?",
                         (f"%{self.token}%", "ip:198.51.100.%"))
            conn.execute("DELETE FROM app.users WHERE username IN (?, ?)", (self.boss, self.member))
            conn.execute("DELETE FROM app.people WHERE name LIKE ?", (f"%{self.token}%",))
            conn.commit()
        finally:
            conn.close()

    def client(self, ip_index=0):
        client = self.app_module.app.test_client()
        client.environ_base["REMOTE_ADDR"] = self.ips[ip_index]
        return client

    def csrf(self, client):
        client.get("/login")
        with client.session_transaction() as s:
            return s["csrf_token"]

    def login(self, client, username, password=None):
        return client.post("/login", data={
            "username": username,
            "password": self.password if password is None else password,
            "csrf_token": self.csrf(client),
        })

    def signed_in(self, client) -> bool:
        return client.get("/preferences").status_code == 200

    def session_csrf(self, client):
        with client.session_transaction() as s:
            return s["csrf_token"]

    def post(self, client, path, data=None):
        return client.post(path, data={"csrf_token": self.session_csrf(client), **(data or {})})

    def message(self, response):
        return parse_qs(urlsplit(response.headers["Location"]).query).get("message", [""])[0]

    def user_row(self, username):
        conn = connect_app_database(expected_database="cardscanner_dev")
        try:
            return conn.execute(
                "SELECT password_hash, session_version, active, role FROM app.users WHERE username = ?",
                (username,),
            ).fetchone()
        finally:
            conn.close()

    def signed_in_client(self, username, ip_index=0):
        client = self.client(ip_index)
        self.assertEqual(self.login(client, username).status_code, 302)
        self.assertTrue(self.signed_in(client))
        return client

    # --------------------------------------------------- self-service password change
    def test_wrong_current_password_cannot_change_the_password(self):
        client = self.signed_in_client(self.member)
        before = self.user_row(self.member)["password_hash"]
        response = self.post(client, "/account/password",
                             {"current_password": "not-my-password", "password": "A-Brand-New-Password-1"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.message(response), "The current password was not correct.")
        self.assertEqual(self.user_row(self.member)["password_hash"], before)
        missing = self.post(client, "/account/password", {"password": "A-Brand-New-Password-1"})
        self.assertEqual(self.user_row(self.member)["password_hash"], before)
        self.assertEqual(missing.status_code, 302)

    def test_correct_current_password_changes_it_and_signs_out_other_devices_only(self):
        here = self.signed_in_client(self.member, 0)
        elsewhere = self.signed_in_client(self.member, 1)
        new_password = f"Changed-Password-{self.token}"
        response = self.post(here, "/account/password",
                             {"current_password": self.password, "password": new_password})
        self.assertEqual(self.message(response), "Password updated.")
        self.assertTrue(self.app_module.check_password_hash(self.user_row(self.member)["password_hash"], new_password))
        self.assertTrue(self.signed_in(here), "the device that changed it stays signed in")
        self.assertFalse(self.signed_in(elsewhere), "other devices are signed out")
        self.assertEqual(self.login(self.client(2), self.member, new_password).status_code, 302)

    def test_repeated_wrong_current_passwords_are_throttled(self):
        client = self.signed_in_client(self.member)
        for _ in range(self.app_module.LOGIN_MAX_ATTEMPTS):
            self.post(client, "/account/password", {"current_password": "nope", "password": "A-Brand-New-Password-1"})
        blocked = self.post(client, "/account/password",
                            {"current_password": self.password, "password": "A-Brand-New-Password-1"})
        self.assertIn("Too many failed attempts", self.message(blocked))
        self.assertTrue(self.app_module.check_password_hash(self.user_row(self.member)["password_hash"], self.password))

    # ------------------------------------------------------------------- revocation
    def test_administrator_reset_revokes_the_targets_sessions(self):
        boss = self.signed_in_client(self.boss, 0)
        victim = self.signed_in_client(self.member, 1)
        response = self.post(boss, f"/admin/users/{self.member}/password", {"password": f"Reset-By-Admin-{self.token}"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.signed_in(victim))
        self.assertTrue(self.signed_in(boss), "the administrator's own session is unaffected")

    def test_sign_out_of_all_devices_ends_every_session(self):
        phone = self.signed_in_client(self.member, 0)
        laptop = self.signed_in_client(self.member, 1)
        other_account = self.signed_in_client(self.boss, 2)
        response = self.post(phone, "/account/sessions/revoke")
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.signed_in(phone))
        self.assertFalse(self.signed_in(laptop))
        self.assertTrue(self.signed_in(other_account), "other accounts are unaffected")
        self.assertEqual(self.login(self.client(3), self.member).status_code, 302)

    def test_deactivating_or_changing_the_role_of_an_account_ends_its_sessions(self):
        boss = self.signed_in_client(self.boss, 0)
        deactivated = self.signed_in_client(self.member, 1)
        self.post(boss, f"/admin/users/{self.member}/toggle")
        self.assertEqual(self.user_row(self.member)["active"], False)
        self.assertFalse(self.signed_in(deactivated))
        self.assertEqual(self.login(self.client(2), self.member).status_code, 302)
        self.assertFalse(self.signed_in(self.client(2)))

        self.post(boss, f"/admin/users/{self.member}/toggle")  # active again
        promoted = self.signed_in_client(self.member, 3)
        self.post(boss, f"/admin/users/{self.member}/role", {"role": "vendor"})
        self.assertFalse(self.signed_in(promoted))

    def test_two_step_login_changes_sign_out_other_devices_but_not_this_one(self):
        here = self.signed_in_client(self.member, 0)
        elsewhere = self.signed_in_client(self.member, 1)
        page = here.get("/account/mfa/setup")
        key = re.search(r'class="mfa-key">([^<]+)<', page.get_data(as_text=True)).group(1).replace(" ", "")
        done = here.post("/account/mfa/enable", data={
            "code": mfa.code_at(key), "csrf_token": self.session_csrf(here)})
        self.assertEqual(done.status_code, 200)
        self.assertTrue(self.signed_in(here))
        self.assertFalse(self.signed_in(elsewhere))

        again = self.client(2)
        self.login(again, self.member)
        self.assertTrue(again.get("/login/mfa").status_code == 200, "now asks for a code")

    def test_sessions_open_before_revocation_existed_are_adopted_then_revocable(self):
        client = self.client(0)
        with client.session_transaction() as s:
            s["username"] = self.member
            s["csrf_token"] = "legacy-session-csrf-token-0123456789abcdef"
        self.assertTrue(self.signed_in(client))
        with client.session_transaction() as s:
            self.assertIn("sv", s)
            self.assertIn("auth_at", s)
        self.post(self.signed_in_client(self.member, 1), "/account/sessions/revoke")
        self.assertFalse(self.signed_in(client))

    # --------------------------------------------------------------------- lifetime
    def test_absolute_lifetime_ends_the_session_even_with_constant_activity(self):
        with patch.object(self.app_module, "SESSION_LIFETIME_HOURS", 1), \
             patch.object(self.app_module, "SESSION_ABSOLUTE_HOURS", 3):
            client = self.signed_in_client(self.member)
            for _ in range(5):
                self.clock[0] += 0.5 * HOUR      # active every 30 minutes: never idle
                if self.clock[0] - 1_800_000_000.0 > 3 * HOUR:
                    break
                self.assertTrue(self.signed_in(client))
            self.clock[0] = 1_800_000_000.0 + 3.1 * HOUR
            self.assertFalse(self.signed_in(client))

    def test_inactivity_still_ends_the_session(self):
        with patch.object(self.app_module, "SESSION_LIFETIME_HOURS", 1), \
             patch.object(self.app_module, "SESSION_ABSOLUTE_HOURS", 100):
            client = self.signed_in_client(self.member)
            self.clock[0] += 0.9 * HOUR
            self.assertTrue(self.signed_in(client))
            self.clock[0] += 1.1 * HOUR
            self.assertFalse(self.signed_in(client))

    def test_administrators_use_the_shorter_limits(self):
        with patch.object(self.app_module, "SESSION_ABSOLUTE_HOURS", 100), \
             patch.object(self.app_module, "ADMIN_SESSION_ABSOLUTE_HOURS", 2), \
             patch.object(self.app_module, "SESSION_LIFETIME_HOURS", 50), \
             patch.object(self.app_module, "ADMIN_SESSION_LIFETIME_HOURS", 50):
            boss = self.signed_in_client(self.boss, 0)
            member = self.signed_in_client(self.member, 1)
            self.clock[0] += 2.5 * HOUR
            self.assertFalse(self.signed_in(boss))
            self.assertTrue(self.signed_in(member))

    def test_a_security_check_does_not_restart_the_absolute_lifetime(self):
        client = self.signed_in_client(self.member)
        with client.session_transaction() as s:
            started = s["auth_at"]
        self.clock[0] += 2 * HOUR
        self.post(client, "/account/password", {"current_password": "wrong", "password": "x" * 14})
        self.post(client, "/account/password", {"current_password": self.password, "password": f"Another-{self.token}"})
        with client.session_transaction() as s:
            self.assertEqual(s["auth_at"], started)
            self.assertGreater(s["last_seen"], started)

    # ------------------------------------------------------------------- throttling
    def test_username_limit_applies_across_different_addresses(self):
        with patch.object(self.app_module, "LOGIN_ACCOUNT_MAX_ATTEMPTS", 4):
            for i in range(4):  # one wrong password from each of four addresses
                self.assertEqual(self.login(self.client(i), self.member, "wrong-password").status_code, 302)
            fresh_address = self.client(4)
            blocked = self.login(fresh_address, self.member)  # the correct password
            self.assertIn("/login", blocked.headers["Location"])
            self.assertFalse(self.signed_in(fresh_address))
            # Another account is not affected by it.
            self.assertTrue(self.signed_in(self.signed_in_client(self.boss, 5)))

    def test_the_username_pause_expires_on_its_own(self):
        a = self.app_module
        with patch.object(a, "LOGIN_ACCOUNT_MAX_ATTEMPTS", 3), patch.object(a, "LOGIN_MAX_ATTEMPTS", 3):
            for i in range(3):
                self.login(self.client(i), self.member, "wrong-password")
            self.assertFalse(self.signed_in(self._login_attempt(3)))
            # blocked_until is compared with the real clock, so move the stored deadline into the past.
            conn = connect_app_database(expected_database="cardscanner_dev")
            try:
                conn.execute("UPDATE app.login_attempts SET blocked_until = 1 WHERE key LIKE ?", (f"acct:%{self.token}%",))
                conn.commit()
            finally:
                conn.close()
            self.assertTrue(self.signed_in(self._login_attempt(4)))

    def _login_attempt(self, ip_index):
        client = self.client(ip_index)
        self.login(client, self.member)
        return client


if __name__ == "__main__":
    unittest.main()
