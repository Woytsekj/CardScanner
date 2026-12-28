"""Cloudflare Turnstile tests. Siteverify is always mocked; no network is used."""
from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

_IMPORT_DATA_DIR = tempfile.mkdtemp(prefix="cardscanner-turnstile-test-import-")
os.environ.setdefault("DATA_DIR", _IMPORT_DATA_DIR)
os.environ["REQUIRE_LOGIN"] = "1"
os.environ["SESSION_SECRET"] = "unit-test-session-secret-0123456789-this-is-not-production"
os.environ.setdefault("ADMIN_USERNAME", "ci-admin")
os.environ.setdefault("ADMIN_PASSWORD", "unit-test-admin-password-0123456789")
os.environ["TRUSTED_HOSTS"] = "localhost,127.0.0.1"
os.environ["LOCAL_HOSTS"] = "localhost,127.0.0.1"
os.environ["PUBLIC_HOSTNAME"] = "localhost"
os.environ["PUBLIC_HTTPS"] = "0"

import app as app_module  # noqa: E402
import turnstile  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

PASSWORD = "correct horse battery staple 42"
SECRET = "0x-test-secret-do-not-leak"
CONFIG = turnstile.Config(True, "0xSITEKEY", SECRET, frozenset({"localhost"}), 5.0)


def fake(body=None, exc=None, status=200):
    response = mock.Mock()
    response.status_code = status
    if status >= 400:
        response.raise_for_status.side_effect = requests.HTTPError("boom")
    response.json.return_value = body
    return mock.Mock(side_effect=exc) if exc else mock.Mock(return_value=response)


GOOD = {"success": True, "hostname": "localhost", "action": "login"}


class VerifyTests(unittest.TestCase):
    def setUp(self):
        turnstile.REPLAY_CACHE._seen.clear()

    def run_verify(self, token="tok-1", config=CONFIG, **post):
        with mock.patch.object(turnstile, "_post", post.pop("mock", None) or fake(GOOD)) as m:
            return turnstile.verify(config, token, action="login", remote_ip="1.2.3.4"), m

    def test_valid_token_accepted_and_secret_sent_only_to_cloudflare(self):
        result, m = self.run_verify()
        self.assertTrue(result.ok)
        url, data, _ = m.call_args.args
        self.assertEqual(url, turnstile.SITEVERIFY_URL)
        self.assertEqual(data["secret"], SECRET)

    def test_disabled_needs_no_token_and_makes_no_request(self):
        result, m = self.run_verify(token=None, config=turnstile.Config())
        self.assertTrue(result.ok)
        m.assert_not_called()

    def test_missing_and_oversized_tokens_rejected_without_a_request(self):
        for token in (None, "", "   ", "x" * 3000):
            result, m = self.run_verify(token=token)
            self.assertFalse(result.ok)
            m.assert_not_called()

    def test_invalid_and_expired_tokens_rejected(self):
        for code in ("invalid-input-response", "timeout-or-duplicate"):
            result, _ = self.run_verify(token="t-" + code, mock=fake({"success": False, "error-codes": [code]}))
            self.assertEqual(result.reason, turnstile.REJECTED)

    def test_replayed_token_rejected_locally_without_second_request(self):
        first, _ = self.run_verify(token="same")
        second, m = self.run_verify(token="same")
        self.assertTrue(first.ok)
        self.assertEqual(second.reason, turnstile.REPLAYED)
        m.assert_not_called()

    def test_hostname_and_action_mismatch_rejected(self):
        r, _ = self.run_verify(token="a", mock=fake({**GOOD, "hostname": "evil.example"}))
        self.assertEqual(r.reason, turnstile.HOSTNAME_MISMATCH)
        r, _ = self.run_verify(token="b", mock=fake({**GOOD, "action": "register"}))
        self.assertEqual(r.reason, turnstile.ACTION_MISMATCH)
        r, _ = self.run_verify(token="c", mock=fake({"success": True, "hostname": "localhost"}))
        self.assertEqual(r.reason, turnstile.ACTION_MISMATCH)

    def test_provider_failures_never_bypass(self):
        cases = [
            fake(exc=requests.Timeout("slow")),
            fake(exc=requests.ConnectionError("down")),
            fake(None, status=500),
            fake(["not", "a", "dict"]),
            fake({"success": False, "error-codes": ["internal-error"]}),
        ]
        for i, mocked in enumerate(cases):
            r, _ = self.run_verify(token=f"p{i}", mock=mocked)
            self.assertFalse(r.ok)
            self.assertEqual(r.reason, turnstile.PROVIDER_ERROR)

    def test_secret_and_token_are_not_logged(self):
        with self.assertLogs("cardscanner.turnstile", level="WARNING") as logs:
            self.run_verify(token="super-secret-token", mock=fake(exc=requests.Timeout(SECRET)))
        text = "\n".join(logs.output)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("super-secret-token", text)
        self.assertNotIn(SECRET, repr(CONFIG))

    def test_config_from_env(self):
        self.assertFalse(turnstile.Config.from_env({}).enabled)
        with self.assertRaises(RuntimeError):
            turnstile.Config.from_env({"TURNSTILE_ENABLED": "1", "TURNSTILE_SITE_KEY": "x"})
        cfg = turnstile.Config.from_env({"TURNSTILE_ENABLED": "true", "TURNSTILE_SITE_KEY": "s",
                                         "TURNSTILE_SECRET_KEY": "k", "TURNSTILE_EXPECTED_HOSTNAME": "A.com, b.com"})
        self.assertEqual(cfg.expected_hostnames, {"a.com", "b.com"})


class LoginIntegrationTests(unittest.TestCase):
    def setUp(self):
        turnstile.REPLAY_CACHE._seen.clear()
        self.temp = tempfile.TemporaryDirectory(prefix="cardscanner-turnstile-test-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        app_module.DB_INV = root / "mtg_inventory.db"
        app_module.DB_ART = root / "missing-art.db"
        app_module._AUTH_READY = False
        app_module.migrate_db()
        old = app_module.TURNSTILE_CONFIG
        self.addCleanup(setattr, app_module, "TURNSTILE_CONFIG", old)
        app_module.TURNSTILE_CONFIG = CONFIG
        old_mfa = app_module.MFA_REQUIRED_MODE
        self.addCleanup(setattr, app_module, "MFA_REQUIRED_MODE", old_mfa)
        app_module.MFA_REQUIRED_MODE = "off"
        conn = app_module.connect_inventory()
        app_module.ensure_people_and_auth(conn)
        conn.execute("INSERT INTO users(username,password_hash,is_admin,role,is_superadmin,active) VALUES(?,?,0,'user',0,1)",
                     ("member", generate_password_hash(PASSWORD)))
        conn.commit()
        conn.close()
        self.client = app_module.app.test_client()

    def csrf(self):
        page = self.client.get("/login").get_data(as_text=True)
        return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    def post(self, token=None, password=PASSWORD, ip="10.0.0.1"):
        data = {"username": "member", "password": password, "csrf_token": self.csrf()}
        if token is not None:
            data[turnstile.FORM_FIELD] = token
        return self.client.post("/login", data=data, environ_overrides={"REMOTE_ADDR": ip})

    def signed_in(self):
        return self.client.get("/preferences").status_code == 200

    def test_widget_and_csp_only_when_enabled_and_secret_never_rendered(self):
        response = self.client.get("/login")
        page = response.get_data(as_text=True)
        self.assertIn('class="cf-turnstile"', page)
        self.assertIn('data-sitekey="0xSITEKEY"', page)
        self.assertIn('data-action="login"', page)
        self.assertNotIn(SECRET, page)
        self.assertIn("challenges.cloudflare.com", response.headers["Content-Security-Policy"])
        app_module.TURNSTILE_CONFIG = turnstile.Config()
        response = self.client.get("/login")
        self.assertNotIn("cf-turnstile", response.get_data(as_text=True))
        self.assertNotIn("cloudflare", response.headers["Content-Security-Policy"])

    def test_valid_token_signs_in(self):
        with mock.patch.object(turnstile, "_post", fake(GOOD)):
            self.post("good")
        self.assertTrue(self.signed_in())

    def test_missing_invalid_and_outage_block_sign_in_even_with_right_password(self):
        with mock.patch.object(turnstile, "_post", fake({"success": False, "error-codes": ["invalid-input-response"]})):
            self.post(None)
            self.assertFalse(self.signed_in())
            self.post("bad")
            self.assertFalse(self.signed_in())
        with mock.patch.object(turnstile, "_post", fake(exc=requests.Timeout())):
            self.post("another")
            self.assertFalse(self.signed_in())

    def test_replayed_token_cannot_sign_in_twice(self):
        with mock.patch.object(turnstile, "_post", fake(GOOD)):
            self.post("once")
            self.assertTrue(self.signed_in())
            self.client = app_module.app.test_client()
            self.post("once")
        self.assertFalse(self.signed_in())

    def test_captcha_failures_do_not_lock_the_account(self):
        for i in range(app_module.LOGIN_ACCOUNT_MAX_ATTEMPTS + 2):
            self.post(None, ip=f"10.1.0.{i}")
        with mock.patch.object(turnstile, "_post", fake(GOOD)):
            self.post("fresh", ip="10.9.9.9")
        self.assertTrue(self.signed_in())

    def test_wrong_password_still_fails_and_still_rate_limits_with_a_valid_token(self):
        with mock.patch.object(turnstile, "_post", fake(GOOD)):
            for i in range(app_module.LOGIN_MAX_ATTEMPTS):
                self.post(f"w{i}", password="wrong")
            self.assertFalse(self.signed_in())
            self.post("right", password=PASSWORD)  # now throttled
        self.assertFalse(self.signed_in())

    def test_disabled_mode_needs_no_token(self):
        app_module.TURNSTILE_CONFIG = turnstile.Config()
        with mock.patch.object(turnstile, "_post") as m:
            self.post(None)
        m.assert_not_called()
        self.assertTrue(self.signed_in())


if __name__ == "__main__":
    unittest.main()
