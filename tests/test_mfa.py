"""Two-step login (TOTP) tests. They use temporary SQLite databases only."""
from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

_IMPORT_DATA_DIR = tempfile.mkdtemp(prefix="cardscanner-mfa-test-import-")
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
import mfa  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

PASSWORD = "correct horse battery staple 42"


class TotpModuleTests(unittest.TestCase):
    def test_matches_the_rfc_6238_test_vector(self):
        secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
        self.assertEqual(mfa.code_at(secret, now=59), "287082")
        self.assertEqual(mfa.code_at(secret, now=1111111109), "081804")

    def test_accepts_one_step_of_clock_drift_but_not_more(self):
        secret = mfa.new_secret()
        now = 1_700_000_000
        self.assertIsNotNone(mfa.verify_totp(secret, mfa.code_at(secret, now - 30), now=now))
        self.assertIsNotNone(mfa.verify_totp(secret, mfa.code_at(secret, now + 30), now=now))
        self.assertIsNone(mfa.verify_totp(secret, mfa.code_at(secret, now - 90), now=now))

    def test_a_code_cannot_be_replayed(self):
        secret = mfa.new_secret()
        now = 1_700_000_000
        code = mfa.code_at(secret, now)
        counter = mfa.verify_totp(secret, code, now=now)
        self.assertIsNotNone(counter)
        self.assertIsNone(mfa.verify_totp(secret, code, last_counter=counter, now=now))

    def test_rejects_malformed_codes(self):
        secret = mfa.new_secret()
        for bad in ("", "abc", "12345", "1234567", "12 34 5x"):
            self.assertIsNone(mfa.verify_totp(secret, bad))

    def test_recovery_codes_are_single_use_and_forgiving_about_format(self):
        key = mfa.recovery_key("material")
        codes = mfa.new_recovery_codes()
        self.assertEqual(len(set(codes)), mfa.RECOVERY_CODE_COUNT)
        hashes = [mfa.hash_recovery_code(c, key) for c in codes]
        remaining = mfa.use_recovery_code(codes[2].lower().replace("-", " "), hashes, key)
        self.assertEqual(len(remaining), mfa.RECOVERY_CODE_COUNT - 1)
        self.assertIsNone(mfa.use_recovery_code(codes[2], remaining, key))
        self.assertTrue(mfa.looks_like_recovery_code(codes[0]))
        self.assertFalse(mfa.looks_like_recovery_code("123456"))

    def test_secret_is_encrypted_and_needs_the_same_key(self):
        secret = mfa.new_secret()
        token = mfa.encrypt_secret(secret, "key-one")
        self.assertNotIn(secret, token)
        self.assertEqual(mfa.decrypt_secret(token, "key-one"), secret)
        self.assertIsNone(mfa.decrypt_secret(token, "key-two"))

    def test_legacy_kdf_known_answers_preserve_v1_stored_key_bytes(self):
        # These outputs are the persisted v1 derivation contract. Changing the
        # construction would strand old Fernet ciphertexts and recovery verifiers.
        material = "backup-compatibility-fixture-application-secret-0123456789"
        self.assertEqual(
            mfa._legacy_derive(material, b"secret").hex(),
            "9e5bf2dc355ca94091c26b5fa99887adf55fbc80a1335b95d5465b3aa1e88fe0",
        )
        self.assertEqual(
            mfa._legacy_derive(material, b"recovery").hex(),
            "d7a5786adc89837375b953ec1fa3ea95b4054d36065bb9139c70a02db4eced90",
        )
        self.assertNotEqual(
            mfa._legacy_derive(material, b"secret"),
            mfa._derive(material, b"secret"),
        )
        self.assertNotEqual(
            mfa._legacy_derive(material, b"recovery"),
            mfa._derive(material, b"recovery"),
        )

    def test_v1_secret_ciphertexts_remain_readable_after_kdf_upgrade(self):
        secret = mfa.new_secret()
        legacy_token = mfa._legacy_fernet("old-deployment-key").encrypt(
            secret.encode("ascii")
        ).decode("ascii")
        self.assertEqual(
            mfa.decrypt_secret(legacy_token, "old-deployment-key"), secret
        )

        current_token = mfa.encrypt_secret(secret, "old-deployment-key")
        self.assertTrue(current_token.startswith(mfa._SECRET_TOKEN_V2_PREFIX))
        self.assertEqual(
            mfa.decrypt_secret(current_token, "old-deployment-key"), secret
        )

    def test_v1_recovery_codes_remain_valid_after_kdf_upgrade(self):
        material = "old-deployment-key"
        codes = mfa.new_recovery_codes()
        legacy_key = mfa._legacy_derive(material, b"recovery")
        legacy_hashes = [mfa.hash_recovery_code(code, legacy_key) for code in codes]

        remaining = mfa.use_recovery_code(
            codes[3], legacy_hashes, mfa.recovery_keys(material)
        )
        self.assertEqual(len(remaining), len(codes) - 1)
        self.assertIsNone(
            mfa.use_recovery_code(codes[3], remaining, mfa.recovery_keys(material))
        )


class TwoStepLoginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cardscanner-mfa-test-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        app_module.DB_INV = root / "mtg_inventory.db"
        app_module.DB_ART = root / "missing-art.db"
        app_module._AUTH_READY = False
        app_module.migrate_db()
        self.old_mode = app_module.MFA_REQUIRED_MODE
        self.addCleanup(setattr, app_module, "MFA_REQUIRED_MODE", self.old_mode)
        app_module.MFA_REQUIRED_MODE = "admins"
        self.old_pending = app_module.MFA_PENDING_SECONDS
        self.addCleanup(setattr, app_module, "MFA_PENDING_SECONDS", self.old_pending)
        self.add_user("boss", "superadmin")
        self.add_user("helper", "admin")
        self.add_user("member", "user")
        self.client = app_module.app.test_client()

    # ---------------------------------------------------------------- helpers
    def db(self) -> sqlite3.Connection:
        return app_module.connect_inventory()

    def add_user(self, name: str, role: str) -> None:
        conn = self.db()
        app_module.ensure_people_and_auth(conn)
        conn.execute(
            "INSERT INTO users(username,password_hash,is_admin,role,is_superadmin,active) VALUES(?,?,?,?,?,1)",
            (name, generate_password_hash(PASSWORD),
             1 if role in {"admin", "superadmin"} else 0, role, 1 if role == "superadmin" else 0),
        )
        conn.commit()
        conn.close()

    def csrf(self, client=None) -> str:
        page = (client or self.client).get("/login").get_data(as_text=True)
        return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    def page_csrf(self, response) -> str:
        return re.search(r'name="csrf_token" value="([^"]+)"', response.get_data(as_text=True)).group(1)

    def password_step(self, name: str, password: str = PASSWORD, client=None):
        client = client or self.client
        return client.post("/login", data={"username": name, "password": password, "csrf_token": self.csrf(client)})

    def logged_in(self, client=None) -> bool:
        return (client or self.client).get("/preferences").status_code == 200

    def second_step(self, path: str, code: str, client=None):
        client = client or self.client
        token = self.page_csrf(client.get(path))
        return client.post(path, data={"code": code, "csrf_token": token})

    def enroll(self, name: str):
        """Sign in as an admin and finish the forced setup. Returns (secret, recovery codes)."""
        response = self.password_step(name)
        self.assertTrue(response.headers["Location"].endswith("/login/mfa/setup"))
        page = self.client.get("/login/mfa/setup").get_data(as_text=True)
        self.assertIn("<svg", page)
        key = re.search(r'class="mfa-key">([^<]+)<', page).group(1).replace(" ", "")
        enrollment_code = mfa.code_at(key)
        done = self.second_step("/login/mfa/setup", enrollment_code)
        self.assertEqual(done.status_code, 200)
        self.enrollment_code = enrollment_code
        codes = re.findall(r"<code>([A-Z0-9]{5}-[A-Z0-9]{5})</code>", done.get_data(as_text=True))
        self.assertEqual(len(codes), mfa.RECOVERY_CODE_COUNT)
        return key, codes

    # ------------------------------------------------------------------ tests
    def test_admin_without_mfa_is_made_to_set_it_up_and_is_not_signed_in_until_then(self):
        response = self.password_step("boss")
        self.assertTrue(response.headers["Location"].endswith("/login/mfa/setup"))
        self.assertFalse(self.logged_in())
        wrong = self.second_step("/login/mfa/setup", "000000")
        self.assertEqual(wrong.status_code, 200)
        self.assertIn("not valid", wrong.get_data(as_text=True))
        self.assertFalse(self.logged_in())

    def test_enrollment_signs_the_admin_in_and_shows_recovery_codes_once(self):
        secret, codes = self.enroll("boss")
        self.assertTrue(self.logged_in())
        conn = self.db()
        row = conn.execute("SELECT mfa_enabled, mfa_secret, mfa_recovery FROM users WHERE username='boss'").fetchone()
        conn.close()
        self.assertEqual(row["mfa_enabled"], 1)
        self.assertNotIn(secret, row["mfa_secret"])
        self.assertEqual(mfa.decrypt_secret(row["mfa_secret"], app_module._mfa_material()), secret)
        stored = row["mfa_recovery"]
        for code in codes:
            self.assertNotIn(code.replace("-", ""), stored)
        self.assertEqual(len(json.loads(stored)), mfa.RECOVERY_CODE_COUNT)

    def test_password_alone_does_not_sign_in_an_enrolled_account(self):
        secret, _ = self.enroll("boss")
        other = app_module.app.test_client()
        response = self.password_step("boss", client=other)
        self.assertTrue(response.headers["Location"].endswith("/login/mfa"))
        self.assertFalse(self.logged_in(other))
        self.assertEqual(other.get("/").status_code, 302)
        wrong = self.second_step("/login/mfa", "123456", client=other)
        self.assertTrue(wrong.headers["Location"].endswith("/login/mfa"))
        self.assertFalse(self.logged_in(other))
        # A fresh code for a later time step works (the enrollment code is already spent).
        import time
        ok = self.second_step("/login/mfa", mfa.code_at(secret, time.time() + 30), client=other)
        self.assertEqual(ok.status_code, 302)
        self.assertTrue(self.logged_in(other))

    def test_a_used_code_cannot_be_used_to_sign_in_again(self):
        secret, _ = self.enroll("boss")
        other = app_module.app.test_client()
        self.password_step("boss", client=other)
        # The code from enrollment was just accepted, so it is spent.
        # Replay the exact code already consumed during enrollment. Generating a
        # new current-time code here could cross a 30-second TOTP boundary and
        # accidentally test a fresh code instead of replay protection.
        replay = self.second_step("/login/mfa", self.enrollment_code, client=other)
        self.assertTrue(replay.headers["Location"].endswith("/login/mfa"))
        self.assertFalse(self.logged_in(other))

    def test_recovery_code_signs_in_once(self):
        _, codes = self.enroll("boss")
        first = app_module.app.test_client()
        self.password_step("boss", client=first)
        self.assertEqual(self.second_step("/login/mfa", codes[0].lower(), client=first).status_code, 302)
        self.assertTrue(self.logged_in(first))
        second = app_module.app.test_client()
        self.password_step("boss", client=second)
        self.second_step("/login/mfa", codes[0], client=second)
        self.assertFalse(self.logged_in(second))

    def test_wrong_codes_lock_the_account_even_after_a_correct_password(self):
        secret, _ = self.enroll("boss")
        attacker = app_module.app.test_client()
        for _ in range(app_module.LOGIN_MAX_ATTEMPTS):
            self.password_step("boss", client=attacker)
            self.second_step("/login/mfa", "000000", client=attacker)
        blocked = self.password_step("boss", client=attacker)
        self.assertEqual(blocked.headers["Location"].split("?")[0], "/login")
        # While locked, even the right password and a valid code get nowhere.
        good = app_module.app.test_client()
        locked = self.password_step("boss", client=good)
        self.assertEqual(locked.headers["Location"].split("?")[0], "/login")
        self.assertEqual(good.get("/login/mfa").headers["Location"].split("?")[0], "/login")
        self.assertFalse(self.logged_in(good))

    def test_pending_sign_in_expires(self):
        self.enroll("boss")
        other = app_module.app.test_client()
        self.password_step("boss", client=other)
        app_module.MFA_PENDING_SECONDS = -1
        self.assertEqual(other.get("/login/mfa").status_code, 302)
        self.assertTrue(other.get("/login/mfa").headers["Location"].endswith("/login"))

    def test_second_step_pages_need_a_password_first(self):
        for path in ("/login/mfa", "/login/mfa/setup"):
            self.assertTrue(self.client.get(path).headers["Location"].endswith("/login"))
        self.assertEqual(self.client.post("/login/mfa", data={"code": "123456"}).status_code, 302)

    def test_ordinary_users_are_not_forced_but_can_opt_in(self):
        response = self.password_step("member")
        self.assertFalse(response.headers["Location"].endswith("/mfa/setup"))
        self.assertTrue(self.logged_in())
        page = self.client.get("/account/mfa/setup")
        self.assertEqual(page.status_code, 200)
        key = re.search(r'class="mfa-key">([^<]+)<', page.get_data(as_text=True)).group(1).replace(" ", "")
        done = self.client.post("/account/mfa/enable", data={"code": mfa.code_at(key), "csrf_token": self.page_csrf(page)})
        self.assertEqual(done.status_code, 200)
        self.assertIn("Save your recovery codes", done.get_data(as_text=True))
        later = app_module.app.test_client()
        self.assertTrue(self.password_step("member", client=later).headers["Location"].endswith("/login/mfa"))

    def test_optional_mfa_can_be_turned_off_with_password_and_code_but_required_mfa_cannot(self):
        self.password_step("member")
        page = self.client.get("/account/mfa/setup")
        key = re.search(r'class="mfa-key">([^<]+)<', page.get_data(as_text=True)).group(1).replace(" ", "")
        self.client.post("/account/mfa/enable", data={"code": mfa.code_at(key), "csrf_token": self.page_csrf(page)})
        token = self.page_csrf(self.client.get("/preferences"))
        import time
        bad = self.client.post("/account/mfa/disable", data={"csrf_token": token, "password": "nope", "code": mfa.code_at(key, time.time() + 30)})
        self.assertEqual(bad.status_code, 302)
        conn = self.db()
        self.assertEqual(conn.execute("SELECT mfa_enabled FROM users WHERE username='member'").fetchone()[0], 1)
        conn.close()
        good = self.client.post("/account/mfa/disable", data={"csrf_token": token, "password": PASSWORD, "code": mfa.code_at(key, time.time() + 30)})
        self.assertEqual(good.status_code, 302)
        conn = self.db()
        self.assertEqual(conn.execute("SELECT mfa_enabled, mfa_secret FROM users WHERE username='member'").fetchone()[:], (0, None))
        conn.close()

        app_module.MFA_REQUIRED_MODE = "all"
        self.assertTrue(app_module.mfa_required_for({"is_admin": 0, "is_superadmin": 0, "role": "user"}))
        refused = self.client.post("/account/mfa/disable", data={"csrf_token": token, "password": PASSWORD, "code": "123456"})
        self.assertIn("required", refused.headers["Location"])

    def test_mfa_can_be_switched_off_for_everyone(self):
        app_module.MFA_REQUIRED_MODE = "off"
        response = self.password_step("boss")
        self.assertFalse("/login/mfa" in response.headers["Location"])
        self.assertTrue(self.logged_in())

    def test_superadmin_can_reset_another_users_mfa_but_not_their_own(self):
        secret, _ = self.enroll("helper")
        self.client.post("/logout", data={"csrf_token": self.page_csrf(self.client.get("/preferences"))})
        self.enroll("boss")
        token = self.page_csrf(self.client.get("/admin"))
        mine = self.client.post("/admin/users/boss/mfa/reset", data={"csrf_token": token})
        self.assertIn("own", mine.headers["Location"].lower().replace("%20", " "))
        conn = self.db()
        self.assertEqual(conn.execute("SELECT mfa_enabled FROM users WHERE username='boss'").fetchone()[0], 1)
        conn.close()
        self.client.post("/admin/users/helper/mfa/reset", data={"csrf_token": token})
        conn = self.db()
        self.assertEqual(conn.execute("SELECT mfa_enabled, mfa_secret FROM users WHERE username='helper'").fetchone()[:], (0, None))
        conn.close()
        again = app_module.app.test_client()
        self.assertTrue(self.password_step("helper", client=again).headers["Location"].endswith("/login/mfa/setup"))

    def test_each_kind_of_account_lands_on_its_usual_page_after_signing_in(self):
        self.add_user("seller", "vendor")
        app_module.MFA_REQUIRED_MODE = "off"
        for name, expected in (("boss", "/"), ("member", "/"), ("seller", "/vending")):
            with self.subTest(account=name):
                client = app_module.app.test_client()
                response = self.password_step(name, client=client)
                self.assertEqual(response.headers["Location"], expected)

    def test_login_page_still_rejects_a_wrong_password(self):
        response = self.password_step("boss", "wrong password")
        self.assertEqual(response.headers["Location"].split("?")[0], "/login")
        self.assertFalse(self.logged_in())


    def test_legacy_mfa_data_is_migrated_and_recovery_hashes_can_be_rotated(self):
        username = "boss"
        material = app_module._mfa_material()
        secret = mfa.new_secret()
        legacy_token = mfa._legacy_fernet(material).encrypt(secret.encode("ascii")).decode("ascii")
        old_codes = mfa.new_recovery_codes()
        legacy_key = mfa._legacy_derive(material, b"recovery")
        legacy_hashes = [mfa.hash_recovery_code(code, legacy_key) for code in old_codes]

        conn = self.db()
        conn.execute(
            "UPDATE users SET mfa_enabled=1, mfa_secret=?, mfa_recovery=?, "
            "mfa_recovery_version=1 WHERE username=?",
            (legacy_token, json.dumps(legacy_hashes), username),
        )
        conn.commit()
        conn.close()

        stats = app_module.migrate_legacy_mfa_data()
        self.assertEqual(stats["secrets_migrated"], 1)
        self.assertEqual(stats["secrets_legacy_remaining"], 0)
        self.assertEqual(stats["recovery_sets_legacy_remaining"], 1)

        conn = self.db()
        row = conn.execute(
            "SELECT mfa_secret, mfa_recovery_version FROM users WHERE username=?",
            (username,),
        ).fetchone()
        conn.close()
        self.assertTrue(row["mfa_secret"].startswith(mfa._SECRET_TOKEN_V2_PREFIX))
        self.assertEqual(mfa.decrypt_secret(row["mfa_secret"], material), secret)
        self.assertEqual(row["mfa_recovery_version"], 1)

        state = app_module.mfa_load(username)
        self.assertEqual(state["recovery_version"], 1)
        self.assertTrue(app_module.mfa_check_code(state, old_codes[0]))

        replacement_codes = mfa.new_recovery_codes()
        app_module.mfa_replace_recovery(username, replacement_codes)
        upgraded = app_module.mfa_load(username)
        self.assertEqual(upgraded["recovery_version"], 2)
        self.assertFalse(app_module.mfa_check_code(upgraded, old_codes[1]))
        upgraded = app_module.mfa_load(username)
        self.assertTrue(app_module.mfa_check_code(upgraded, replacement_codes[0]))
        self.assertFalse(app_module.mfa_check_code(app_module.mfa_load(username), replacement_codes[0]))

    def test_migration_upgrades_empty_recovery_sets_and_skips_unreadable_totp(self):
        conn = self.db()
        conn.execute(
            "UPDATE users SET mfa_enabled=1, mfa_secret=?, mfa_recovery='[]', "
            "mfa_recovery_version=1 WHERE username='boss'",
            ("not-a-valid-legacy-ciphertext",),
        )
        conn.commit()
        conn.close()

        stats = app_module.migrate_legacy_mfa_data()
        self.assertEqual(stats["secrets_unresolved"], 1)
        self.assertGreaterEqual(stats["empty_recovery_sets_upgraded"], 1)
        self.assertEqual(stats["secrets_legacy_remaining"], 1)
        self.assertEqual(stats["recovery_sets_legacy_remaining"], 0)
        state = app_module.mfa_load("boss")
        self.assertEqual(state["recovery_version"], 2)

    def test_preferences_identifies_legacy_recovery_codes_for_replacement(self):
        self.enroll("boss")
        conn = self.db()
        conn.execute(
            "UPDATE users SET mfa_recovery_version=1 WHERE username='boss'"
        )
        conn.commit()
        conn.close()
        page = self.client.get("/preferences").get_data(as_text=True)
        self.assertIn("Your recovery codes use the older key format", page)
        self.assertIn("Replace legacy recovery codes", page)

if __name__ == "__main__":
    unittest.main()
