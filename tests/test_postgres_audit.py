"""PostgreSQL tests for the security audit log (#80): migration, append-only
guards, retention, hash chain, and event recording through the real routes.

They use synthetic accounts in the disposable development database only. The
audit table is append-only by design, so these tests add rows and never delete
them (except through the retention routine, which is itself under test).
"""
from __future__ import annotations

import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import psycopg

from postgres.postgres_app_db import connect_app_database

import audit

POSTGRES_ENABLED = bool(
    os.environ.get("CARD_SCANNER_POSTGRES_DSN")
    and os.environ.get("CARD_SCANNER_DATABASE_BACKEND") == "postgres"
)


@unittest.skipUnless(POSTGRES_ENABLED, "Run with CARD_SCANNER_DATABASE_BACKEND=postgres")
class PostgreSQLAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from postgres.postgres_db import open_pool

        open_pool()
        import app as app_module

        if app_module.DATABASE_BACKEND != "postgres":
            raise RuntimeError("These tests require PostgreSQL app mode")
        cls.app_module = app_module
        cls._old = (app_module.MFA_REQUIRED_MODE, app_module.AUDIT_FAILURE_MODE)
        app_module.MFA_REQUIRED_MODE = "off"
        app_module.AUDIT_FAILURE_MODE = "closed"

    @classmethod
    def tearDownClass(cls):
        from postgres.postgres_db import close_pool

        cls.app_module.MFA_REQUIRED_MODE, cls.app_module.AUDIT_FAILURE_MODE = cls._old
        close_pool()

    def setUp(self):
        a = self.app_module
        self.token = uuid4().hex[:12]
        self.password = f"Start-Password-{self.token}-xyz"
        self.boss = f"pg-audit-boss-{self.token}"
        self.helper = f"pg-audit-admin-{self.token}"
        self.member = f"pg-audit-user-{self.token}"
        self.ip = f"198.51.100.{int(self.token[:2], 16) % 200 + 1}"
        conn = connect_app_database(expected_database="cardscanner_dev")
        try:
            for name, role, admin, superadmin in (
                (self.boss, "superadmin", True, True),
                (self.helper, "admin", True, False),
                (self.member, "user", False, False),
            ):
                conn.execute(
                    "INSERT INTO app.users (username, password_hash, is_admin, role, is_superadmin, active) "
                    "VALUES (?, ?, ?, ?, ?, TRUE)",
                    (name, a.generate_password_hash(self.password), admin, role, superadmin),
                )
            conn.commit()
        finally:
            conn.close()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        conn = connect_app_database(expected_database="cardscanner_dev")
        try:
            conn.execute("DELETE FROM app.login_attempts WHERE key LIKE ? OR key LIKE ?", (f"%{self.token}%", "ip:198.51.100.%"))
            conn.execute("DELETE FROM app.users WHERE username LIKE ?", (f"pg-audit-%-{self.token}%",))
            conn.execute("DELETE FROM app.people WHERE name LIKE ?", (f"%{self.token}%",))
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

    def login(self, client, name, password=None):
        return client.post("/login", data={
            "username": name, "password": self.password if password is None else password,
            "csrf_token": self.csrf(client)})

    def signed_in(self, name):
        client = self.client()
        self.login(client, name)
        return client

    def post(self, client, path, **data):
        with client.session_transaction() as s:
            token = s["csrf_token"]
        return client.post(path, data={**data, "csrf_token": token})

    def events(self, event=None, who=None):
        conn = connect_app_database(expected_database="cardscanner_dev")
        try:
            sql = "SELECT * FROM app.audit_log WHERE 1=1"
            params: list = []
            if event:
                sql += " AND event_type = ?"; params.append(event)
            if who:
                sql += " AND (actor_username = ? OR target_username = ?)"; params += [who, who]
            return [dict(r) for r in conn.execute(sql + " ORDER BY id", tuple(params)).fetchall()]
        finally:
            conn.close()

    # ---------------------------------------------------------------- schema
    def test_table_indexes_and_guards_exist(self):
        conn = connect_app_database(expected_database="cardscanner_dev")
        try:
            cols = {r["column_name"] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema='app' AND table_name='audit_log'").fetchall()}
            self.assertTrue({"occurred_at", "event_type", "outcome", "actor_username", "target_username",
                             "client_ip", "details", "prev_hash", "row_hash"} <= cols)
            idx = {r["indexname"] for r in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname='app' AND tablename='audit_log'").fetchall()}
            self.assertTrue({"idx_audit_log_time", "idx_audit_log_event", "idx_audit_log_actor", "idx_audit_log_target"} <= idx)
            trig = {r["tgname"] for r in conn.execute(
                "SELECT tgname FROM pg_trigger WHERE tgrelid='app.audit_log'::regclass AND NOT tgisinternal").fetchall()}
            self.assertEqual(trig, {"audit_log_row_guard", "audit_log_truncate_guard"})
        finally:
            conn.close()

    def test_rows_cannot_be_edited_deleted_or_truncated_directly(self):
        self.login(self.client(), self.member)
        for sql in ("UPDATE app.audit_log SET outcome='failure'", "DELETE FROM app.audit_log", "TRUNCATE app.audit_log"):
            conn = connect_app_database(expected_database="cardscanner_dev")
            try:
                with self.assertRaises(psycopg.Error, msg=sql):
                    conn.execute(sql)
            finally:
                conn.rollback()
                conn.close()

    def test_outcome_values_are_constrained(self):
        conn = connect_app_database(expected_database="cardscanner_dev")
        try:
            with self.assertRaises(psycopg.Error):
                conn.execute(
                    "INSERT INTO app.audit_log(occurred_at,event_type,outcome,key_id,prev_hash,row_hash) "
                    "VALUES ('x','logout','bogus','k','p','r')")
        finally:
            conn.rollback()
            conn.close()

    # ---------------------------------------------------------------- chain and retention
    def test_chain_verifies_after_real_activity(self):
        self.login(self.client(), self.member)
        self.login(self.client(), self.member, "wrong wrong wrong wrong")
        conn = connect_app_database(expected_database="cardscanner_dev")
        try:
            result = audit.verify(conn, postgres=True, key=self.app_module._audit_key())
        finally:
            conn.close()
        self.assertTrue(result["ok"], result)
        self.assertGreaterEqual(result["checked"], 2)

    def test_retention_removes_only_expired_rows_through_the_guarded_path(self):
        a = self.app_module
        conn = connect_app_database(expected_database="cardscanner_dev")
        try:
            old = datetime.now(timezone.utc) - timedelta(days=4000)
            for i in range(2):
                audit.record(conn, postgres=True, key=a._audit_key(), event="logout", outcome="success",
                             actor=f"pg-retention-{self.token}", now=old + timedelta(seconds=i))
            removed, top = audit.prune(conn, postgres=True, days=365)
        finally:
            conn.close()
        self.assertGreaterEqual(removed, 2)
        self.assertEqual(self.events(who=f"pg-retention-{self.token}"), [])
        conn = connect_app_database(expected_database="cardscanner_dev")
        try:
            self.assertTrue(audit.verify(conn, postgres=True, key=a._audit_key())["ok"])
        finally:
            conn.close()

    # ---------------------------------------------------------------- events through the PostgreSQL routes
    def test_sign_in_events(self):
        self.login(self.client(), self.member)
        row = self.events("login_success", self.member)[0]
        self.assertEqual((row["actor_username"], row["outcome"], row["client_ip"]), (self.member, "success", self.ip))
        self.login(self.client(), self.member, "not the right password 123")
        bad = self.events("login_failure", self.member)[0]
        self.assertEqual(json.loads(bad["details"]), {"reason": "wrong password"})
        self.login(self.client(), "typed-password-in-name-box-" + self.token)
        unknown = [e for e in self.events("login_failure") if str(e["target_username"]).startswith("unknown:")]
        self.assertTrue(unknown)
        self.assertNotIn("name-box-" + self.token, json.dumps(self.events("login_failure")))

    def test_account_administration_events(self):
        client = self.signed_in(self.boss)
        new = f"pg-audit-new-{self.token}"
        self.post(client, "/admin/users", username=new, password=self.password, role="user")
        self.assertEqual(self.events("account_created", new)[0]["actor_username"], self.boss)
        self.post(client, f"/admin/users/{new}/toggle")
        self.assertEqual(len(self.events("account_deactivated", new)), 1)
        self.post(client, f"/admin/users/{new}/toggle")
        self.assertEqual(len(self.events("account_activated", new)), 1)
        self.post(client, f"/admin/users/{new}/password", password="a brand new password 12345")
        self.assertEqual(len(self.events("password_reset_by_admin", new)), 1)
        self.post(client, f"/admin/users/{new}/role", role="vendor")
        self.assertEqual(json.loads(self.events("role_changed", new)[0]["details"])["new_role"], "vendor")
        self.post(client, f"/admin/users/{new}/delete")
        self.assertEqual(len(self.events("account_deleted", new)), 1)
        blob = json.dumps(self.events(who=new))
        self.assertNotIn("a brand new password", blob)
        self.assertNotIn("scrypt:", blob)
        self.assertNotIn("pbkdf2:", blob)

    def test_own_password_change_and_sign_out_everywhere(self):
        client = self.signed_in(self.member)
        self.post(client, "/account/password", current_password="nope nope nope nope", password="another good passphrase 99")
        self.assertEqual(self.events("password_change", self.member)[0]["outcome"], "failure")
        self.post(client, "/account/password", current_password=self.password, password="another good passphrase 99")
        self.assertEqual(len(self.events("password_changed", self.member)), 1)
        self.post(client, "/account/sessions/revoke")
        self.assertEqual(len(self.events("sessions_revoked", self.member)), 1)

    # ---------------------------------------------------------------- access and safe failure
    def test_only_superadmins_can_read_the_log(self):
        boss = self.signed_in(self.boss)
        page = boss.get("/admin/audit")
        self.assertEqual(page.status_code, 200)
        self.assertIn(self.boss, page.get_data(as_text=True))
        for name in (self.helper, self.member):
            client = self.signed_in(name)
            self.assertEqual(client.get("/admin/audit").status_code, 403, name)
            self.assertEqual(self.post(client, "/admin/audit/verify").status_code, 403, name)
        self.assertEqual(self.client().get("/admin/audit").status_code, 302)
        self.post(boss, "/admin/audit/verify")
        self.assertIn("Chain intact", boss.get("/admin/audit").get_data(as_text=True))

    def test_sign_in_refused_when_the_log_cannot_be_written(self):
        client = self.client()
        with patch.object(audit, "record", side_effect=psycopg.OperationalError("down")), \
                self.assertLogs("cardscanner.audit", level="WARNING"):
            self.login(client, self.member)
        self.assertEqual(client.get("/preferences").status_code, 302)


if __name__ == "__main__":
    unittest.main()
