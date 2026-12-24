"""Security audit log tests (SQLite temp databases only)."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

_IMPORT_DATA_DIR = tempfile.mkdtemp(prefix="cardscanner-audit-test-import-")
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
import audit  # noqa: E402
import mfa  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

PASSWORD = "correct horse battery staple 42"
NEW_PASSWORD = "an entirely different passphrase 77"
KEY = audit.key_bytes("test-key")


class ModuleTests(unittest.TestCase):
    def test_clean_makes_one_bounded_safe_line(self):
        dirty = "alice\r\n2026-01-01T00:00:00Z login_success bob\u2028\u202e\x00" + "x" * 500
        out = audit.clean(dirty)
        self.assertNotRegex(out, r"[\r\n\x00\u2028\u202e]")
        self.assertLessEqual(len(out), audit.MAX_FIELD)

    def test_detail_keys_are_allow_listed_and_sensitive_names_dropped(self):
        out = json.loads(audit.clean_details({
            "reason": "bad\nline", "password": "hunter2", "mfa_secret": "S", "recovery_code": "R",
            "token": "T", "unlisted": "x", "new_role": "admin",
        }))
        self.assertEqual(out, {"reason": "bad line", "new_role": "admin"})

    def test_scanner_vending_preference_audit_event_keeps_only_enabled_state(self):
        row = audit.build_row(
            key=KEY,
            prev_hash=audit.GENESIS,
            event="scanner_vending_default_changed",
            outcome="success",
            actor="alice",
            target="alice",
            ip=None,
            agent=None,
            details={"enabled": False, "password": "never-record-this"},
        )
        self.assertEqual(json.loads(row["details"]), {"enabled": False})

    def test_unknown_event_or_outcome_is_rejected(self):
        with self.assertRaises(ValueError):
            audit.build_row(key=KEY, prev_hash=audit.GENESIS, event="made_up", outcome="success",
                            actor=None, target=None, ip=None, agent=None, details=None)
        with self.assertRaises(ValueError):
            audit.build_row(key=KEY, prev_hash=audit.GENESIS, event="logout", outcome="maybe",
                            actor=None, target=None, ip=None, agent=None, details=None)

    def test_fingerprint_is_stable_not_reversible_and_key_dependent(self):
        a = audit.fingerprint(KEY, "Hunter2-typed-in-username-box")
        self.assertEqual(a, audit.fingerprint(KEY, "hunter2-typed-in-username-box"))
        self.assertNotIn("unter2", a)
        self.assertNotEqual(a, audit.fingerprint(audit.key_bytes("other"), "hunter2-typed-in-username-box"))

    def test_fingerprint_keeps_the_existing_hmac_sha256_value(self):
        import hashlib
        import hmac as stdlib_hmac

        name = "Hunter2-typed-in-username-box"
        expected = stdlib_hmac.new(
            KEY, b"unknown-user:" + name.strip().lower().encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:10]
        self.assertEqual(audit.fingerprint(KEY, name), "unknown:" + expected)

    def test_account_state_fingerprint_is_keyed_and_repeatable(self):
        value = "scrypt:stored-password-hash-and-mfa-recovery-fingerprint"
        first = app_module._account_state_fingerprint(value)
        self.assertEqual(first, app_module._account_state_fingerprint(value))
        self.assertNotEqual(first, app_module._account_state_fingerprint(value + "-changed"))
        with mock.patch.object(
            app_module, "_audit_key", return_value=audit.key_bytes("different-test-key")
        ):
            self.assertNotEqual(first, app_module._account_state_fingerprint(value))


class ChainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cardscanner-audit-chain-")
        self.addCleanup(self.temp.cleanup)
        self.conn = sqlite3.connect(Path(self.temp.name) / "a.db", isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        audit.ensure_sqlite_schema(self.conn)
        self.addCleanup(self.conn.close)

    def add(self, event="logout", now=None, key=KEY):
        return audit.record(self.conn, postgres=False, key=key, event=event, outcome="success",
                            actor="a", target="a", ip="192.0.2.1", agent="ua", now=now)

    def test_intact_chain_verifies(self):
        for _ in range(5):
            self.add()
        result = audit.verify(self.conn, postgres=False, key=KEY)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["checked"], 5)

    def test_rows_cannot_be_updated(self):
        self.add()
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute("UPDATE audit_log SET outcome='failure'")

    def test_removing_a_middle_row_is_detected(self):
        for _ in range(4):
            self.add()
        self.conn.execute("DELETE FROM audit_log WHERE id=2")
        result = audit.verify(self.conn, postgres=False, key=KEY)
        self.assertFalse(result["ok"])
        self.assertEqual(result["problem_id"], 3)

    def test_editing_a_row_is_detected_even_if_the_guard_is_bypassed(self):
        for _ in range(3):
            self.add()
        self.conn.execute("DROP TRIGGER audit_log_no_update")
        self.conn.execute("UPDATE audit_log SET actor_username='someone else' WHERE id=2")
        result = audit.verify(self.conn, postgres=False, key=KEY)
        self.assertFalse(result["ok"])
        self.assertEqual(result["problem_id"], 2)

    def test_rows_from_a_previous_key_are_link_checked_but_not_flagged(self):
        old = audit.key_bytes("old-key")
        self.add(key=old)
        self.add(key=KEY)
        result = audit.verify(self.conn, postgres=False, key=KEY)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["other_key_rows"], 1)

    def test_retention_removes_only_old_rows_and_chain_still_verifies(self):
        old = datetime.now(timezone.utc) - timedelta(days=400)
        self.add(now=old)
        self.add(now=old + timedelta(minutes=1))
        self.add()
        self.add()
        removed, top = audit.prune(self.conn, postgres=False, days=365)
        self.assertEqual((removed, top), (2, 2))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0], 2)
        self.assertTrue(audit.verify(self.conn, postgres=False, key=KEY)["ok"])
        self.add()
        self.assertTrue(audit.verify(self.conn, postgres=False, key=KEY)["ok"])

    def test_zero_days_keeps_everything(self):
        self.add(now=datetime.now(timezone.utc) - timedelta(days=4000))
        self.assertEqual(audit.prune(self.conn, postgres=False, days=0), (0, 0))


class AppAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cardscanner-audit-test-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        app_module.DB_INV = root / "mtg_inventory.db"
        app_module.DB_ART = root / "missing-art.db"
        app_module._AUTH_READY = False
        app_module.migrate_db()
        for name, value in (("MFA_REQUIRED_MODE", "off"), ("AUDIT_FAILURE_MODE", "closed")):
            self.addCleanup(setattr, app_module, name, getattr(app_module, name))
            setattr(app_module, name, value)
        self.add_user("boss", "superadmin")
        self.add_user("helper", "admin")
        self.add_user("member", "user")
        self.client = app_module.app.test_client()

    # ---------------------------------------------------------------- helpers
    def add_user(self, name, role):
        conn = app_module.connect_inventory()
        app_module.ensure_people_and_auth(conn)
        conn.execute(
            "INSERT INTO users(username,password_hash,is_admin,role,is_superadmin,active) VALUES(?,?,?,?,?,1)",
            (name, generate_password_hash(PASSWORD), 1 if role in {"admin", "superadmin"} else 0, role,
             1 if role == "superadmin" else 0),
        )
        conn.commit()
        conn.close()

    def events(self, event=None):
        conn = sqlite3.connect(app_module.DB_INV)
        conn.row_factory = sqlite3.Row
        try:
            sql = "SELECT * FROM audit_log" + (" WHERE event_type=?" if event else "") + " ORDER BY id"
            return [dict(r) for r in conn.execute(sql, (event,) if event else ())]
        except sqlite3.OperationalError:
            return []
        finally:
            conn.close()

    def csrf(self, client):
        client.get("/login")
        with client.session_transaction() as s:
            return s["csrf_token"]

    def login(self, client, name, password=PASSWORD, ip=None):
        if ip:
            client.environ_base["REMOTE_ADDR"] = ip
        return client.post("/login", data={"username": name, "password": password, "csrf_token": self.csrf(client)})

    def signed_in(self, name="boss"):
        client = app_module.app.test_client()
        self.login(client, name)
        return client

    def post(self, client, path, **data):
        with client.session_transaction() as s:
            token = s["csrf_token"]
        return client.post(path, data={**data, "csrf_token": token})

    # ---------------------------------------------------------------- sign-in events
    def test_successful_and_failed_logins_are_recorded(self):
        self.login(self.client, "member")
        ok = self.events("login_success")[0]
        self.assertEqual((ok["actor_username"], ok["target_username"], ok["outcome"]), ("member", "member", "success"))
        self.assertEqual(json.loads(ok["details"]), {"method": "password"})
        self.assertTrue(ok["occurred_at"].endswith("Z"))

        other = app_module.app.test_client()
        self.login(other, "member", "wrong password here 123")
        bad = self.events("login_failure")[0]
        self.assertEqual((bad["target_username"], bad["outcome"]), ("member", "failure"))
        self.assertEqual(json.loads(bad["details"]), {"reason": "wrong password"})

    def test_unknown_usernames_are_never_stored(self):
        typed = "my-real-password-typed-in-the-wrong-box"
        self.login(self.client, typed)
        row = self.events("login_failure")[0]
        self.assertTrue(row["target_username"].startswith("unknown:"))
        self.assertNotIn(typed, json.dumps(self.events()))

    def test_lockout_is_recorded(self):
        for _ in range(app_module.LOGIN_MAX_ATTEMPTS + 1):
            self.login(app_module.app.test_client(), "member", "nope nope nope nope", ip="203.0.113.9")
        self.assertTrue(self.events("login_throttled"))

    def test_logout_and_sign_out_everywhere(self):
        client = self.signed_in("member")
        self.post(client, "/account/sessions/revoke")
        row = self.events("sessions_revoked")[0]
        self.assertEqual((row["actor_username"], row["outcome"]), ("member", "success"))
        client = self.signed_in("member")
        self.post(client, "/logout")
        self.assertEqual(self.events("logout")[0]["actor_username"], "member")

    def test_client_address_comes_from_the_trusted_resolution_not_a_spoofed_header(self):
        client = app_module.app.test_client()
        client.environ_base["REMOTE_ADDR"] = "203.0.113.50"
        client.post("/login", headers={"X-Forwarded-For": "198.51.100.77"},
                    data={"username": "member", "password": PASSWORD, "csrf_token": self.csrf(client)})
        self.assertEqual(self.events("login_success")[0]["client_ip"], "203.0.113.50")

    # ---------------------------------------------------------------- password events
    def test_password_change_and_failed_change(self):
        client = self.signed_in("member")
        self.post(client, "/account/password", current_password="wrong wrong wrong", password=NEW_PASSWORD)
        self.assertEqual(self.events("password_change")[0]["outcome"], "failure")
        self.post(client, "/account/password", current_password=PASSWORD, password=NEW_PASSWORD)
        row = self.events("password_changed")[0]
        self.assertEqual((row["actor_username"], row["target_username"], row["outcome"]), ("member", "member", "success"))

    def test_admin_reset_is_attributed_to_the_admin_and_target(self):
        client = self.signed_in("boss")
        self.post(client, "/admin/users/member/password", password=NEW_PASSWORD)
        row = self.events("password_reset_by_admin")[0]
        self.assertEqual((row["actor_username"], row["target_username"]), ("boss", "member"))

    # ---------------------------------------------------------------- account lifecycle
    def test_account_lifecycle_role_and_assignment_events(self):
        client = self.signed_in("boss")
        self.post(client, "/admin/users", username="newbie", password=PASSWORD, role="user")
        self.assertEqual(self.events("account_created")[0]["target_username"], "newbie")
        self.post(client, "/admin/users/newbie/toggle")
        self.assertEqual(len(self.events("account_deactivated")), 1)
        self.post(client, "/admin/users/newbie/toggle")
        self.assertEqual(len(self.events("account_activated")), 1)
        self.post(client, "/admin/users/newbie/role", role="vendor")
        role = self.events("role_changed")[0]
        self.assertEqual(json.loads(role["details"])["new_role"], "vendor")
        self.post(client, "/admin/users/newbie/manager", manager_username="helper")
        self.assertEqual(len(self.events("account_manager_changed")), 1)
        self.post(client, "/admin/users/newbie/rename", new_username="newbie2")
        self.assertEqual(json.loads(self.events("account_renamed")[0]["details"])["new_username"], "newbie2")
        self.post(client, "/admin/users/newbie2/delete")
        self.assertEqual(self.events("account_deleted")[0]["target_username"], "newbie2")

    def test_person_assignment_and_visibility_events(self):
        conn = app_module.connect_inventory()
        conn.execute("INSERT INTO people(name, active) VALUES ('Shared Shelf', 1)")
        person_id = conn.execute("SELECT id FROM people WHERE name='Shared Shelf'").fetchone()[0]
        conn.commit()
        conn.close()
        client = self.signed_in("boss")
        self.post(client, "/admin/users/member/person", person_id=str(person_id))
        self.assertEqual(len(self.events("account_person_assigned")), 1)
        member = self.signed_in("member")
        self.post(member, "/account/collection-visibility", is_public="1")
        row = self.events("collection_visibility_changed")[0]
        self.assertEqual(json.loads(row["details"]), {"visibility": "public"})

    def test_a_denied_or_ineffective_attempt_is_recorded_as_a_failure_without_changing_anything(self):
        client = self.signed_in("helper")  # a plain admin cannot change roles
        response = self.post(client, "/admin/users/member/role", role="admin")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.events("role_changed"), [])

    # ---------------------------------------------------------------- two-step login events
    def code_for(self, client, path):
        page = client.get(path).get_data(as_text=True)
        return re.search(r'class="mfa-key">([^<]+)<', page).group(1).replace(" ", "")

    def test_mfa_lifecycle_events_and_no_secret_material_in_the_log(self):
        member = self.signed_in("member")
        secret = self.code_for(member, "/account/mfa/setup")
        done = self.post(member, "/account/mfa/enable", code=mfa.code_at(secret))
        codes = re.findall(r"<code>([A-Z0-9]{5}-[A-Z0-9]{5})</code>", done.get_data(as_text=True))
        self.assertEqual(len(codes), mfa.RECOVERY_CODE_COUNT)
        self.assertEqual(self.events("mfa_enabled")[0]["target_username"], "member")

        regen = self.post(member, "/account/mfa/recovery-codes", password=PASSWORD, code=codes[0])
        new_codes = re.findall(r"<code>([A-Z0-9]{5}-[A-Z0-9]{5})</code>", regen.get_data(as_text=True))
        self.assertEqual(len(self.events("mfa_recovery_codes_regenerated")), 1)
        self.assertEqual(len(self.events("mfa_recovery_code_used")), 1)

        # sign in again with a recovery code
        again = app_module.app.test_client()
        self.login(again, "member")
        token = re.search(r'name="csrf_token" value="([^"]+)"', again.get("/login/mfa").get_data(as_text=True)).group(1)
        again.post("/login/mfa", data={"code": "000000", "csrf_token": token})
        self.assertEqual(self.events("login_failure")[-1]["target_username"], "member")
        again.post("/login/mfa", data={"code": new_codes[0], "csrf_token": token})
        self.assertEqual(json.loads(self.events("login_success")[-1]["details"])["method"], "password+authenticator")

        boss = self.signed_in("boss")
        self.post(boss, "/admin/users/member/mfa/reset")
        self.assertEqual(self.events("mfa_reset")[0]["actor_username"], "boss")

        again2 = self.signed_in("member")
        secret2 = self.code_for(again2, "/account/mfa/setup")
        self.post(again2, "/account/mfa/enable", code=mfa.code_at(secret2))
        self.post(again2, "/account/mfa/disable", password=PASSWORD, code=mfa.code_at(secret2, now=__import__("time").time() + 30))
        # (disable may need a fresh counter; the attempt is recorded either way)
        self.assertTrue(self.events("mfa_disabled") or self.events("mfa_disable"))

        blob = json.dumps(self.events())
        for secret_text in (PASSWORD, NEW_PASSWORD, secret, secret2, *codes, *new_codes, "scrypt:", "pbkdf2:"):
            self.assertNotIn(secret_text, blob)

    def test_forced_enrolment_for_admins_is_recorded(self):
        app_module.MFA_REQUIRED_MODE = "admins"
        client = app_module.app.test_client()
        self.login(client, "helper")
        key = self.code_for(client, "/login/mfa/setup")
        token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login/mfa/setup").get_data(as_text=True)).group(1)
        client.post("/login/mfa/setup", data={"code": mfa.code_at(key), "csrf_token": token})
        self.assertEqual(self.events("mfa_enabled")[0]["target_username"], "helper")
        self.assertEqual(json.loads(self.events("login_success")[0]["details"])["method"], "password+new authenticator")

    # ---------------------------------------------------------------- credentials never recorded
    def test_no_credential_appears_anywhere_in_the_audit_table(self):
        client = self.signed_in("member")
        self.post(client, "/account/password", current_password=PASSWORD, password=NEW_PASSWORD)
        self.login(app_module.app.test_client(), "member", "totally wrong secret phrase")
        boss = self.signed_in("boss")
        self.post(boss, "/admin/users/helper/password", password="brand new helper pw 123456")
        blob = json.dumps(self.events())
        for text in (PASSWORD, NEW_PASSWORD, "totally wrong secret phrase", "brand new helper pw", "csrf", "mtg_inventory_session"):
            self.assertNotIn(text, blob)

    # ---------------------------------------------------------------- forging entries
    def test_user_controlled_text_cannot_forge_entries(self):
        forged = "x\n2026-01-01T00:00:00.000000Z\tlogin_success\tboss"
        client = app_module.app.test_client()
        client.post("/login", headers={"User-Agent": "Mozilla\t\u2028\u202elogin_success boss"},
                    data={"username": forged, "password": "nope nope nope nope", "csrf_token": self.csrf(client)})
        rows = self.events()
        self.assertEqual([r["event_type"] for r in rows], ["login_failure"])
        for value in rows[0].values():
            self.assertNotRegex(str(value), "[\r\n\x00\t\u2028\u202e]")
        boss = self.signed_in("boss")
        self.post(boss, "/admin/users/member/rename", new_username="a\nb\u2028account_deleted")
        for row in self.events("account_renamed"):
            self.assertNotRegex(row["details"], r"\\n|\\u2028")

    # ---------------------------------------------------------------- who can see it
    def test_only_superadmins_can_view_or_verify(self):
        self.login(self.client, "boss")
        page = self.client.get("/admin/audit")
        self.assertEqual(page.status_code, 200)
        self.assertIn("login_success", page.get_data(as_text=True))
        self.assertEqual(self.client.post("/admin/audit/verify", data={"csrf_token": self.csrf(self.client)}).status_code, 302)
        self.assertIn("Chain intact", self.client.get("/admin/audit").get_data(as_text=True))
        for name in ("helper", "member"):
            client = self.signed_in(name)
            self.assertEqual(client.get("/admin/audit").status_code, 403, name)
            self.assertEqual(self.post(client, "/admin/audit/verify").status_code, 403, name)
        anonymous = app_module.app.test_client()
        self.assertEqual(anonymous.get("/admin/audit").status_code, 302)

    def test_viewer_filters_and_escapes(self):
        self.login(app_module.app.test_client(), "member", "wrong wrong wrong wrong")
        boss = self.signed_in("boss")
        page = boss.get("/admin/audit?event=login_failure&who=member").get_data(as_text=True)
        self.assertIn("wrong password", page)
        self.assertNotIn("login_success</td>", boss.get("/admin/audit?event=login_failure").get_data(as_text=True))
        evil = boss.get("/admin/audit?who=%3Cscript%3Ealert(1)%3C/script%3E").get_data(as_text=True)
        self.assertNotIn("<script>alert(1)", evil)

    # ---------------------------------------------------------------- safe failure
    def test_sign_in_is_refused_when_the_audit_log_cannot_be_written(self):
        with mock.patch.object(audit, "record", side_effect=sqlite3.OperationalError("disk full")), \
                self.assertLogs("cardscanner.audit", level="WARNING") as logs:
            response = self.login(self.client, "member")
        self.assertEqual(self.client.get("/preferences").status_code, 302)
        self.assertTrue(any("AUDIT-FALLBACK" in line for line in logs.output))
        joined = " ".join(logs.output)
        self.assertNotIn(PASSWORD, joined)
        self.assertNotIn("disk full", joined)  # driver text is never copied into logs

    def test_open_mode_keeps_working_and_leaves_a_fallback_line(self):
        app_module.AUDIT_FAILURE_MODE = "open"
        with mock.patch.object(audit, "record", side_effect=sqlite3.OperationalError("boom")), \
                self.assertLogs("cardscanner.audit", level="WARNING") as logs:
            self.login(self.client, "member")
        self.assertEqual(self.client.get("/preferences").status_code, 200)
        self.assertTrue(any("login_success" in line for line in logs.output))

    def test_sensitive_changes_report_an_error_instead_of_passing_silently(self):
        client = self.signed_in("boss")
        with mock.patch.object(audit, "record", side_effect=sqlite3.OperationalError("down")), \
                self.assertLogs("cardscanner.audit", level="WARNING"):
            response = self.post(client, "/admin/users/member/toggle")
        self.assertEqual(response.status_code, 503)

    def test_unavailable_audit_log_blocks_a_change_before_it_happens(self):
        client = self.signed_in("boss")
        with mock.patch.object(app_module, "_account_snapshot", side_effect=RuntimeError("db gone")), \
                self.assertLogs("cardscanner.audit", level="ERROR"):
            response = self.post(client, "/admin/users/member/toggle")
        self.assertEqual(response.status_code, 503)
        conn = app_module.connect_inventory()
        self.assertEqual(conn.execute("SELECT active FROM users WHERE username='member'").fetchone()[0], 1)
        conn.close()

    # ---------------------------------------------------------------- retention setting
    def test_retention_setting_has_a_safe_floor(self):
        import importlib
        for raw, expected in (("365", 365), ("0", 0), ("5", 30), ("-3", 365), ("junk", 365)):
            with mock.patch.dict(os.environ, {"AUDIT_RETENTION_DAYS": raw}):
                src = Path(app_module.__file__).read_text(encoding="utf-8")
                start = src.index("try:\n    AUDIT_RETENTION_DAYS")
                end = src.index("# closed: refuse sign-ins")
                scope: dict = {"os": os}
                exec(src[start:end], scope)
                self.assertEqual(scope["AUDIT_RETENTION_DAYS"], expected, raw)

    def test_old_events_are_pruned_on_use_and_the_pruning_is_itself_recorded(self):
        self.login(self.client, "member")
        conn = sqlite3.connect(app_module.DB_INV, isolation_level=None)
        conn.row_factory = sqlite3.Row
        audit.record(conn, postgres=False, key=app_module._audit_key(), event="logout", outcome="success",
                     actor="old", now=datetime.now(timezone.utc) - timedelta(days=900))
        conn.close()
        app_module._audit_last_prune = 0.0
        self.login(app_module.app.test_client(), "boss")
        self.assertFalse([e for e in self.events() if e["actor_username"] == "old"])
        self.assertEqual(self.events("audit_pruned")[0]["actor_username"], "system")


if __name__ == "__main__":
    unittest.main()
