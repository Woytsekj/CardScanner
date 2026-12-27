"""Privacy-conscious, tamper-evident security audit log.

Design rules (see docs/AUDIT_LOGGING.md):

* Only an allow-list of event types and detail keys can be stored, and every
  user-controlled value is normalised (control characters removed, length
  capped) so it cannot forge or break up other entries.
* Credentials never reach this module: there is no field for them, detail keys
  that look sensitive are dropped, and unknown keys are discarded.
* Rows are append-only. Each row carries an HMAC that covers the previous
  row's HMAC, so edits, deletions in the middle, or reordering are detectable.
  Retention may remove the oldest rows; the oldest remaining row is the anchor.
* The functions take an open DB connection and work on PostgreSQL (the
  supported database) and, until #82 removes it, SQLite.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import unicodedata

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import hmac as crypto_hmac
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

EVENT_TYPES = frozenset({
    # Sign-in
    "login_success", "login_failure", "login_throttled", "login_captcha_failed", "logout",
    "sessions_revoked", "session_revoke",
    # Passwords
    "password_changed", "password_change", "password_reset_by_admin", "password_reset",
    # Two-step login
    "mfa_enabled", "mfa_enable", "mfa_disabled", "mfa_disable", "mfa_reset", "mfa_reset_attempt",
    "mfa_recovery_codes_regenerated", "mfa_recovery_regenerate", "mfa_recovery_code_used",
    # Accounts
    "account_created", "account_create", "account_deleted", "account_delete",
    "account_activated", "account_deactivated", "account_status_change",
    "account_renamed", "account_rename",
    # Roles and assignments
    "role_changed", "role_change", "account_manager_changed", "manager_change",
    "account_person_assigned", "person_assignment_change",
    # Collection security settings
    "collection_visibility_changed", "collection_visibility_change",
    # Desktop scanner preferences
    "scanner_vending_default_changed", "scanner_vending_default_change",
    # Server-wide announcements (notification center)
    "announcement_created",
    # Housekeeping
    "audit_pruned",
})
OUTCOMES = frozenset({"success", "failure", "denied"})
DETAIL_KEYS = frozenset({
    "reason", "method", "old_role", "new_role", "old_manager", "new_manager",
    "old_person_id", "new_person_id", "new_username", "visibility",
    "removed", "recipients", "through_id", "cutoff", "role", "sessions_revoked", "attempt", "enabled",
})
_SENSITIVE = re.compile(r"pass|secret|token|code|hash|cookie|authoriz|key|otp", re.I)
# Control characters, DEL, C1, line/paragraph separators and bidi overrides.
_UNSAFE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069\ufeff]")

PG_LOCK_ID = 7_801_001
GENESIS = "0" * 64

MAX_FIELD = 150
MAX_AGENT = 160
MAX_DETAIL = 120

DDL_SQLITE = (
    """CREATE TABLE IF NOT EXISTS audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        occurred_at TEXT NOT NULL,
        event_type TEXT NOT NULL,
        outcome TEXT NOT NULL,
        actor_username TEXT,
        target_username TEXT,
        client_ip TEXT,
        user_agent TEXT,
        details TEXT NOT NULL DEFAULT '{}',
        key_id TEXT NOT NULL,
        prev_hash TEXT NOT NULL,
        row_hash TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_time ON audit_log(occurred_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_event ON audit_log(event_type, occurred_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_actor ON audit_log(lower(actor_username))",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_target ON audit_log(lower(target_username))",
    """CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log
       BEGIN SELECT RAISE(ABORT, 'audit_log rows are append-only'); END""",
)


def clean(value: Any, limit: int = MAX_FIELD) -> str:
    """Normalise a user-controlled value so it is one safe, bounded line."""
    text = unicodedata.normalize("NFC", str(value if value is not None else ""))
    text = _UNSAFE.sub(" ", text)
    text = " ".join(text.split())
    return text[:limit]


def key_bytes(secret: str) -> bytes:
    return hashlib.sha256(b"cardscanner-audit-v1:" + secret.encode("utf-8")).digest()


def key_id(key: bytes) -> str:
    return hashlib.sha256(b"id:" + key).hexdigest()[:8]


def keyed_hmac_sha256(key: bytes, value: bytes) -> str:
    """Return a keyed SHA-256 digest for pseudonyms and transient fingerprints."""
    digest = crypto_hmac.HMAC(key, hashes.SHA256())
    digest.update(value)
    return digest.finalize().hex()


def fingerprint(key: bytes, name: str) -> str:
    """Stable, non-reversible stand-in for an unknown username."""
    # Keep the same HMAC-SHA256 output so historical pseudonyms remain linkable.
    message = b"unknown-user:" + name.strip().lower().encode("utf-8")
    return "unknown:" + keyed_hmac_sha256(key, message)[:10]


def clean_details(details: dict | None) -> str:
    out: dict[str, Any] = {}
    for name, value in sorted((details or {}).items()):
        if name not in DETAIL_KEYS or _SENSITIVE.search(name):
            continue
        if isinstance(value, bool) or value is None:
            out[name] = value
        elif isinstance(value, int):
            out[name] = value
        else:
            out[name] = clean(value, MAX_DETAIL)
    return json.dumps(out, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _row_hash(key: bytes, prev_hash: str, fields: Iterable[str]) -> str:
    payload = "\x1f".join([prev_hash, *fields]).encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _fields(row: dict) -> list[str]:
    return [
        str(row["occurred_at"]), str(row["event_type"]), str(row["outcome"]),
        row["actor_username"] or "", row["target_username"] or "",
        row["client_ip"] or "", row["user_agent"] or "", str(row["details"]),
    ]


def ensure_sqlite_schema(conn) -> None:
    for statement in DDL_SQLITE:
        conn.execute(statement)


def build_row(*, key: bytes, prev_hash: str, event: str, outcome: str, actor: str | None,
              target: str | None, ip: str | None, agent: str | None,
              details: dict | None, now: datetime | None = None) -> dict:
    if event not in EVENT_TYPES:
        raise ValueError(f"Unknown audit event type: {event!r}")
    if outcome not in OUTCOMES:
        raise ValueError(f"Unknown audit outcome: {outcome!r}")
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    row = {
        "occurred_at": stamp.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "event_type": event,
        "outcome": outcome,
        "actor_username": clean(actor) or None,
        "target_username": clean(target) or None,
        "client_ip": clean(ip, 64) or None,
        "user_agent": clean(agent, MAX_AGENT) or None,
        "details": clean_details(details),
    }
    row["key_id"] = key_id(key)
    row["prev_hash"] = prev_hash
    row["row_hash"] = _row_hash(key, prev_hash, _fields(row))
    return row


def record(conn, *, postgres: bool, key: bytes, event: str, outcome: str,
           actor: str | None = None, target: str | None = None, ip: str | None = None,
           agent: str | None = None, details: dict | None = None,
           now: datetime | None = None) -> dict:
    """Append one event. Serialised so the hash chain never forks."""
    if postgres:
        conn.execute("SELECT pg_advisory_xact_lock(?)", (PG_LOCK_ID,))
    else:
        conn.execute("BEGIN IMMEDIATE")
    try:
        last = conn.execute("SELECT row_hash FROM " + _table(postgres) + " ORDER BY id DESC LIMIT 1").fetchone()
        prev = str(last[0]) if last else GENESIS
        row = build_row(key=key, prev_hash=prev, event=event, outcome=outcome, actor=actor,
                        target=target, ip=ip, agent=agent, details=details, now=now)
        conn.execute(
            f"INSERT INTO {_table(postgres)}(occurred_at,event_type,outcome,actor_username,target_username,"
            "client_ip,user_agent,details,key_id,prev_hash,row_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (row["occurred_at"], event, outcome, row["actor_username"], row["target_username"],
             row["client_ip"], row["user_agent"], row["details"], row["key_id"], prev, row["row_hash"]),
        )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    return row


def _table(postgres: bool) -> str:
    return "app.audit_log" if postgres else "audit_log"


def _as_dict(row) -> dict:
    return {k: row[k] for k in (
        "id", "occurred_at", "event_type", "outcome", "actor_username", "target_username",
        "client_ip", "user_agent", "details", "key_id", "prev_hash", "row_hash")}


def fetch(conn, *, postgres: bool, event: str = "", outcome: str = "", who: str = "",
          limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
    where, params = [], []
    if event in EVENT_TYPES:
        where.append("event_type = ?"); params.append(event)
    if outcome in OUTCOMES:
        where.append("outcome = ?"); params.append(outcome)
    who = clean(who)
    if who:
        where.append("(lower(actor_username) = lower(?) OR lower(target_username) = lower(?))")
        params += [who, who]
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    table = _table(postgres)
    total = int(conn.execute(f"SELECT COUNT(*) FROM {table}{clause}", tuple(params)).fetchone()[0])
    rows = conn.execute(
        f"SELECT * FROM {table}{clause} ORDER BY id DESC LIMIT ? OFFSET ?",
        tuple(params) + (int(limit), int(offset)),
    ).fetchall()
    out = []
    for row in rows:
        item = _as_dict(row)
        try:
            item["detail_map"] = json.loads(item["details"] or "{}")
        except ValueError:
            item["detail_map"] = {}
        out.append(item)
    return out, total


def verify(conn, *, postgres: bool, key: bytes, batch: int = 1000) -> dict:
    """Walk the chain. Links are always checked; HMACs only for rows signed with this key."""
    table = _table(postgres)
    result = {"ok": True, "checked": 0, "other_key_rows": 0, "problem": "", "problem_id": None}
    last_id, prev_hash, first = 0, None, True
    current_key_id = key_id(key)
    while True:
        rows = conn.execute(
            f"SELECT * FROM {table} WHERE id > ? ORDER BY id ASC LIMIT ?", (last_id, batch)
        ).fetchall()
        if not rows:
            return result
        for raw in rows:
            row = _as_dict(raw)
            last_id = int(row["id"])
            if not first and row["prev_hash"] != prev_hash:
                result.update(ok=False, problem="chain link broken (a row was removed, inserted or reordered)", problem_id=last_id)
                return result
            if row["key_id"] == current_key_id:
                if not hmac.compare_digest(_row_hash(key, row["prev_hash"], _fields(row)), str(row["row_hash"])):
                    result.update(ok=False, problem="row contents do not match their signature", problem_id=last_id)
                    return result
            else:
                result["other_key_rows"] += 1
            prev_hash, first = row["row_hash"], False
            result["checked"] += 1


def prune(conn, *, postgres: bool, days: int, now: datetime | None = None) -> tuple[int, int]:
    """Delete rows older than ``days``. Returns (removed, highest_removed_id)."""
    if days <= 0:
        return 0, 0
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    table = _table(postgres)
    row = conn.execute(f"SELECT COUNT(*), COALESCE(MAX(id),0) FROM {table} WHERE occurred_at < ?", (cutoff,)).fetchone()
    count, top = int(row[0]), int(row[1])
    if not count:
        return 0, 0
    try:
        if postgres:
            conn.execute("SET LOCAL app.audit_retention = 'on'")
        else:
            conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"DELETE FROM {table} WHERE occurred_at < ?", (cutoff,))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    return count, top
