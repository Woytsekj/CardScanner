from __future__ import annotations

import csv
import io
import logging
import json
import os
import re
import sqlite3
from difflib import SequenceMatcher
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
import hmac
import hashlib
import requests
import threading
import time
import zipfile
try:
    from thefuzz import fuzz, process
except ImportError:  # Optional fallback for minimal test/dev environments.
    fuzz = process = None

from flask import Flask, g, jsonify, render_template, request, send_file, send_from_directory, redirect, url_for, session, flash
from functools import wraps
from secrets import token_urlsafe
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.parse import urlparse
from uuid import uuid4
from werkzeug.security import check_password_hash, generate_password_hash

import audit
import mfa
import notifications
import turnstile
from proxy_trust import TrustedProxyFix, parse_trusted_proxies
from flask.sessions import SecureCookieSessionInterface

from postgres.user_errors import UserInputError

from scryfall_catalog import ensure_art_catalog_schema

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR))
DATA_DIR.mkdir(parents=True, exist_ok=True)
# Keep actively accessed SQLite databases off network filesystems. DB_DIR defaults
# to DATA_DIR so existing deployments retain their current storage layout.
DB_DIR = Path(os.environ.get("DB_DIR", str(DATA_DIR)))
DB_DIR.mkdir(parents=True, exist_ok=True)

DB_INV = DB_DIR / "mtg_inventory.db"
DB_ART = DB_DIR / "mtg_art_hashes.db"
PRICES_FILE = DATA_DIR / "tcg_prices.json"
PRICE_META_FILE = DATA_DIR / "price_sync.json"
SESSION_SECRET = os.environ.get("SESSION_SECRET", "").strip()
REQUIRE_LOGIN = os.environ.get("REQUIRE_LOGIN", "1").strip().lower() not in {"0", "false", "no", "off"}
PUBLIC_HTTPS = os.environ.get("PUBLIC_HTTPS", "1").strip().lower() not in {"0", "false", "no", "off"}
# Session policy. A session ends after the idle time with no activity OR the
# absolute time since the password was entered, whichever comes first. Neither
# is extended by MFA prompts or re-checks; only a full new sign-in starts a new
# absolute window. Administrators get shorter limits than other accounts.
SESSION_LIFETIME_HOURS = max(1, int(os.environ.get("SESSION_LIFETIME_HOURS", "12")))  # idle limit
SESSION_ABSOLUTE_HOURS = max(1, int(os.environ.get("SESSION_ABSOLUTE_HOURS", "168")))
ADMIN_SESSION_LIFETIME_HOURS = max(1, int(os.environ.get("ADMIN_SESSION_LIFETIME_HOURS", "4")))
ADMIN_SESSION_ABSOLUTE_HOURS = max(1, int(os.environ.get("ADMIN_SESSION_ABSOLUTE_HOURS", "24")))
PUBLIC_HOSTNAME = os.environ.get("PUBLIC_HOSTNAME", "cards.stinkywar.com").strip().lower()
TRUSTED_HOSTS = {h.strip().lower() for h in os.environ.get("TRUSTED_HOSTS", "").split(",") if h.strip()}
LOCAL_HOSTS = {h.strip().lower() for h in os.environ.get("LOCAL_HOSTS", "127.0.0.1,localhost,192.168.4.27").split(",") if h.strip()}
TRUSTED_HOSTS.update(LOCAL_HOSTS)
if PUBLIC_HOSTNAME:
    TRUSTED_HOSTS.add(PUBLIC_HOSTNAME)
LOGIN_MAX_ATTEMPTS = max(3, int(os.environ.get("LOGIN_MAX_ATTEMPTS", "5")))
# Failed attempts against one username from ANY address before that username is
# paused. It is deliberately higher than the per-address limit and the pause
# always expires, so it cannot be used to lock someone out for good.
LOGIN_ACCOUNT_MAX_ATTEMPTS = max(LOGIN_MAX_ATTEMPTS, int(os.environ.get("LOGIN_ACCOUNT_MAX_ATTEMPTS", "20")))
LOGIN_LOCKOUT_MINUTES = max(1, int(os.environ.get("LOGIN_LOCKOUT_MINUTES", "15")))
LOGIN_WINDOW_MINUTES = max(LOGIN_LOCKOUT_MINUTES, int(os.environ.get("LOGIN_WINDOW_MINUTES", "15")))
VENDOR_USERNAME = os.environ.get("VENDOR_USERNAME", "").strip()
VENDOR_INITIAL_PASSWORD = os.environ.get("VENDOR_PASSWORD", "")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin").strip() or "admin"
ADMIN_INITIAL_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
# Two-step login (authenticator-app codes). MFA_REQUIRED: "admins" (default) makes
# administrators set it up at their next sign-in, "all" requires it for every
# account, "off" leaves it optional for everyone.
MFA_REQUIRED_MODE = os.environ.get("MFA_REQUIRED", "admins").strip().lower()
if MFA_REQUIRED_MODE not in {"admins", "all", "off"}:
    MFA_REQUIRED_MODE = "admins"
TURNSTILE_CONFIG = turnstile.Config.from_env(os.environ)  # optional; off by default
MFA_ISSUER = os.environ.get("MFA_ISSUER", "CardScanner").strip()[:60] or "CardScanner"
MFA_PENDING_SECONDS = 600
# Security audit log (docs/AUDIT_LOGGING.md). 0 keeps events forever; otherwise
# the minimum is 30 days so a typo cannot wipe the trail.
try:
    AUDIT_RETENTION_DAYS = int(os.environ.get("AUDIT_RETENTION_DAYS", "365") or 365)
except ValueError:
    AUDIT_RETENTION_DAYS = 365
if AUDIT_RETENTION_DAYS < 0:
    AUDIT_RETENTION_DAYS = 365
elif 0 < AUDIT_RETENTION_DAYS < 30:
    AUDIT_RETENTION_DAYS = 30
# closed: refuse sign-ins, and report an error for sensitive changes, when the
# audit log cannot be written. open: keep working and rely on the fallback line
# in the application log.
AUDIT_FAILURE_MODE = "open" if os.environ.get("AUDIT_FAILURE_MODE", "closed").strip().lower() == "open" else "closed"
# Read, dismissed and expired in-app notifications are removed after this many
# days. Unread, unexpired ones are kept. 0 keeps everything (expired ones still go).
try:
    NOTIFICATION_RETENTION_DAYS = max(0, int(os.environ.get("NOTIFICATION_RETENTION_DAYS", "90")))
except ValueError:
    NOTIFICATION_RETENTION_DAYS = 90
DISPLAY_TIMEZONE = os.environ.get("DISPLAY_TIMEZONE", "America/New_York").strip() or "America/New_York"
SCRYFALL_USER_AGENT = os.environ.get("SCRYFALL_USER_AGENT", "MTGScannerInventory/1.0 (local inventory)").strip()
SCRYFALL_TIMEOUT = float(os.environ.get("SCRYFALL_TIMEOUT", "10"))
SCRYFALL_BULK_TIMEOUT = float(os.environ.get("SCRYFALL_BULK_TIMEOUT", "120"))
SCRYFALL_BULK_META_FILE = DATA_DIR / "scryfall_bulk_sync.json"
SCRYFALL_CATALOG_META_FILE = DATA_DIR / "scryfall_catalog_sync.json"
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
PRICE_ALERT_ENABLED = os.environ.get("PRICE_ALERT_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
PRICE_ALERT_LOOKBACK_DAYS = max(1, int(os.environ.get("PRICE_ALERT_LOOKBACK_DAYS", "30")))
PRICE_ALERT_COOLDOWN_DAYS = max(0, int(os.environ.get("PRICE_ALERT_COOLDOWN_DAYS", "7")))
PRICE_ALERT_MIN_DOLLARS = max(0.0, float(os.environ.get("PRICE_ALERT_MIN_DOLLARS", "2.00")))
PRICE_ALERT_MIN_PERCENT = max(0.0, float(os.environ.get("PRICE_ALERT_MIN_PERCENT", "25")))
PRICE_ALERT_MIN_OWNED_VALUE_GAIN = max(0.0, float(os.environ.get("PRICE_ALERT_MIN_OWNED_VALUE_GAIN", "10.00")))
PRICE_HISTORY_DAYS = max(30, int(os.environ.get("PRICE_HISTORY_DAYS", "365")))

# Mobile OCR is loaded lazily so the web service can start normally. The reader
# and card-name list are local-only and cached per worker; no image/OCR text is
# sent to Scryfall.
_SCANNER_MOBILE_EASYOCR_READER = None
_SCANNER_MOBILE_EASYOCR_LOCK = threading.Lock()
_SCANNER_MOBILE_NAMES_CACHE_KEY = None
_SCANNER_MOBILE_NAMES_CACHE: list[str] = []
_SCANNER_MOBILE_SET_CODES_CACHE_KEY = None
_SCANNER_MOBILE_SET_CODES_CACHE: set[str] = set()

# Reusable, transactionally consistent SQLite snapshot for desktop scanner downloads.
_SCANNER_CLIENT_ART_SNAPSHOT_LOCK = threading.Lock()
_SCANNER_CLIENT_ART_SNAPSHOT_SIGNATURE = None
_SCANNER_CLIENT_ART_SNAPSHOT_PATH = None
_SCANNER_CLIENT_ART_SNAPSHOT_INFO: dict[str, Any] = {}

# Whitelisted inventory sort expressions. These are mapped server-side so request
# parameters can never become raw SQL.
SORTS = {
    "date": "i.scan_time",
    "name": "i.name COLLATE NOCASE",
    "set": "COALESCE(i.set_code, '') COLLATE NOCASE",
    "number": "COALESCE(i.collector_number, a.collector_number) COLLATE NOCASE",
    "cmc": "COALESCE(cm.mana_value, -1)",
    "quantity": "IFNULL(i.quantity, 1)",
    "finish": "IFNULL(NULLIF(i.finish, ''), 'normal') COLLATE NOCASE",
    "owner": "IFNULL(i.owner, 'Me') COLLATE NOCASE",
    "scanned": "CAST(i.price AS REAL)",
    # Price-based sorts are whitelisted here, but calculated after the query
    # because the correct value depends on the row's Normal/Foil finish.
    "normal": "i.scan_time",
    "foil": "i.scan_time",
    "price": "i.scan_time",
    "value": "i.scan_time",
}

app = Flask(__name__)

# SQLite remains the default until the PostgreSQL application migration
# is complete. PostgreSQL mode is explicitly opt-in.
DATABASE_BACKEND = os.environ.get(
    "CARD_SCANNER_DATABASE_BACKEND", "sqlite"
).strip().lower()

if DATABASE_BACKEND not in {"sqlite", "postgres"}:
    raise RuntimeError(
        "CARD_SCANNER_DATABASE_BACKEND must be either 'sqlite' or 'postgres'"
    )
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024
app.secret_key = SESSION_SECRET
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = False  # overridden per request below
app.config["SESSION_COOKIE_NAME"] = "mtg_inventory_session"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=max(SESSION_LIFETIME_HOURS, ADMIN_SESSION_LIFETIME_HOURS))
app.config["SESSION_REFRESH_EACH_REQUEST"] = True

class LocalAwareSessionInterface(SecureCookieSessionInterface):
    """Use Secure cookies on HTTPS/public requests, but allow HTTP LAN access.

    The cookie remains HttpOnly + SameSite=Lax in both modes. Because the cookie
    is host-only, a local-IP cookie is not reused by the public hostname.
    """
    def get_cookie_secure(self, app):
        return bool(request.is_secure)

app.session_interface = LocalAwareSessionInterface()
# Forwarded client IP / scheme are believed only when the direct peer is a
# trusted proxy (TRUSTED_PROXIES). X-Forwarded-Host is never trusted, so the
# host allow-list cannot be bypassed. See docs/DEPLOYMENT_SECURITY.md.
TRUSTED_PROXIES = parse_trusted_proxies(os.environ.get("TRUSTED_PROXIES"))
app.wsgi_app = TrustedProxyFix(app.wsgi_app, TRUSTED_PROXIES)


def _display_tz() -> ZoneInfo:
    try:
        return ZoneInfo(DISPLAY_TIMEZONE)
    except ZoneInfoNotFoundError:
        app.logger.warning("Unknown DISPLAY_TIMEZONE=%s; falling back to UTC", DISPLAY_TIMEZONE)
        return ZoneInfo("UTC")


def parse_stored_datetime(value: Any) -> datetime | None:
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                pass
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_display_tz())


def format_local_datetime(value: Any) -> str:
    dt = parse_stored_datetime(value)
    if not dt:
        return "—"
    return dt.strftime("%Y-%m-%d %H:%M:%S %Z")


@app.template_filter("localdt")
def localdt_filter(value: Any) -> str:
    return format_local_datetime(value)



def connect_inventory() -> sqlite3.Connection:
    """Open an inventory connection without changing database-wide journal mode.

    journal_mode is persistent for the database and should be initialized once
    during startup, not repeatedly by concurrent request workers.
    """
    if DATABASE_BACKEND == "postgres":
        raise RuntimeError(
            "PostgreSQL mode is active, but this application connection path "
            "has not been migrated. Refusing to fall back to SQLite."
        )
    conn = sqlite3.connect(DB_INV, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def enable_inventory_wal(conn: sqlite3.Connection) -> None:
    """Enable WAL once during startup, retrying brief locks from other containers."""
    current = conn.execute("PRAGMA journal_mode").fetchone()
    if current and str(current[0]).lower() == "wal":
        return

    for attempt in range(6):
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()
            if mode and str(mode[0]).lower() == "wal":
                return
            raise sqlite3.OperationalError(
                f"Could not enable SQLite WAL mode (reported mode: {mode[0] if mode else 'unknown'})"
            )
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 5:
                raise
            time.sleep(0.25 * (attempt + 1))


def normalize_finish(value: Any) -> str:
    """Normalize a physical finish without collapsing etched into ordinary foil."""
    value = str(value or "normal").strip().lower().replace("_", " ").replace("-", " ")
    value = " ".join(value.split())
    if value in {"etched", "foil etched", "etched foil"}:
        return "etched"
    if value in {
        "foil", "traditional foil", "surge foil", "galaxy foil",
        "textured foil", "glossy foil",
    }:
        return "foil"
    return "normal"


def finish_count_bucket(value: Any) -> str:
    """Return the legacy two-bucket summary category while retaining row finish."""
    return "normal" if normalize_finish(value) == "normal" else "foil"


def _import_foil_flag(value: Any) -> bool | None:
    """Return an explicit foil flag, preserving false rather than relying on truthiness."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().casefold().replace("_", " ").replace("-", " ")
    if text in {"", "unknown", "none", "null"}:
        return None
    if text in {"1", "true", "yes", "y", "foil", "etched", "etched foil", "traditional foil"}:
        return True
    if text in {"0", "false", "no", "n", "nonfoil", "non foil", "normal"}:
        return False
    if "foil" in text or text == "etched":
        return True
    return None


def _first_import_value(source: dict[str, Any], *keys: str) -> tuple[Any, bool]:
    for key in keys:
        if key in source and source[key] is not None and str(source[key]).strip() != "":
            return source[key], True
    return None, False


def _imported_finish(entry: dict[str, Any], card_obj: dict[str, Any] | None = None) -> str:
    """Normalize importer finish data, honoring explicit false flags and modifier lists."""
    card_obj = card_obj if isinstance(card_obj, dict) else {}
    flag, present = _first_import_value(entry, "isFoil", "is_foil", "foil", "is foil")
    if not present:
        flag, present = _first_import_value(card_obj, "isFoil", "is_foil", "foil", "is foil")
    parsed_flag = _import_foil_flag(flag) if present else None
    if present and parsed_flag is not None:
        return "foil" if parsed_flag else "normal"

    finish_value, finish_present = _first_import_value(entry, "finish", "printing", "treatment")
    if not finish_present:
        finish_value, finish_present = _first_import_value(card_obj, "finish", "printing", "treatment")
    if finish_present:
        return normalize_finish(finish_value)

    # Some exporters represent foil as a card modifier rather than isFoil/finish.
    # Do not treat unrelated modifiers (e.g. full-art or borderless) as foil.
    for source in (entry, card_obj):
        modifiers = source.get("modifiers")
        if isinstance(modifiers, str):
            values = [modifiers]
        elif isinstance(modifiers, (list, tuple, set)):
            values = list(modifiers)
        elif isinstance(modifiers, dict):
            values = [key for key, enabled in modifiers.items() if enabled]
        else:
            values = []
        if any("foil" in str(value).casefold() or str(value).casefold() == "etched" for value in values):
            return "foil"
    return "normal"


def _normalize_tcgplayer_id(value: Any) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return str(int(float(value)))
    except (TypeError, ValueError):
        clean = str(value).strip()
        return clean or None


def ensure_card_mapping_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS card_price_mapping (
            scryfall_id TEXT PRIMARY KEY,
            tcgplayer_id TEXT,
            finishes_json TEXT,
            card_name TEXT,
            set_code TEXT,
            collector_number TEXT,
            resolved_at TEXT NOT NULL
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_card_price_mapping_tcg ON card_price_mapping(tcgplayer_id)")
    conn.commit()


def _art_db_tcgplayer_id(scryfall_id: str) -> str | None:
    if not DB_ART.exists():
        return None
    try:
        conn = sqlite3.connect(DB_ART)
        row = conn.execute("SELECT tcgplayer_id FROM card_art WHERE scryfall_id = ? LIMIT 1", (scryfall_id,)).fetchone()
        conn.close()
        return _normalize_tcgplayer_id(row[0]) if row else None
    except sqlite3.Error:
        return None


def _upsert_card_metadata(conn: sqlite3.Connection, scryfall_id: str, data: dict[str, Any]) -> None:
    colors = data.get("colors") if isinstance(data.get("colors"), list) else []
    identity = data.get("color_identity") if isinstance(data.get("color_identity"), list) else []
    legalities = data.get("legalities") if isinstance(data.get("legalities"), dict) else {}
    colors_text = "".join(str(x).upper() for x in colors)
    conn.execute(
        """INSERT INTO card_metadata
           (scryfall_id,name,type_line,colors_json,colors_text,color_identity_json,mana_value,mana_cost,oracle_text,oracle_id,legalities_json,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(scryfall_id) DO UPDATE SET
             name=excluded.name, type_line=excluded.type_line, colors_json=excluded.colors_json,
             colors_text=excluded.colors_text, color_identity_json=excluded.color_identity_json,
             mana_value=excluded.mana_value, mana_cost=excluded.mana_cost, oracle_text=excluded.oracle_text,
             oracle_id=excluded.oracle_id, legalities_json=excluded.legalities_json, updated_at=excluded.updated_at""",
        (scryfall_id, data.get("name"), data.get("type_line"), json.dumps(colors, separators=(",", ":")),
         colors_text, json.dumps(identity, separators=(",", ":")), data.get("mana_value"), data.get("mana_cost"),
         data.get("oracle_text"), data.get("oracle_id"), json.dumps(legalities, separators=(",", ":")),
         datetime.now(timezone.utc).isoformat()),
    )
    printed_name = str(data.get("printed_name") or "").strip()
    canonical_name = str(data.get("name") or "").strip()
    if printed_name and canonical_name and printed_name.casefold() != canonical_name.casefold():
        conn.execute("INSERT OR IGNORE INTO card_aliases(scryfall_id, alias) VALUES (?, ?)", (scryfall_id, printed_name))


def resolve_scryfall_mapping(scryfall_id: str, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    sid = str(scryfall_id or "").strip()
    empty = {"scryfall_id": sid, "tcgplayer_id": None, "finishes": [], "name": None, "set": None, "collector_number": None}
    if not sid:
        return empty
    own_conn = False
    if conn is None:
        conn = connect_inventory(); own_conn = True
    try:
        ensure_card_mapping_table(conn)
        cached = conn.execute("SELECT tcgplayer_id, finishes_json, card_name, set_code, collector_number FROM card_price_mapping WHERE scryfall_id=?", (sid,)).fetchone()
        if cached:
            try: finishes = json.loads(cached[1] or "[]")
            except json.JSONDecodeError: finishes = []
            return {"scryfall_id": sid, "tcgplayer_id": _normalize_tcgplayer_id(cached[0]), "finishes": finishes if isinstance(finishes,list) else [], "name": cached[2], "set": cached[3], "collector_number": cached[4]}
        local_tcg = _art_db_tcgplayer_id(sid)
        if local_tcg:
            conn.execute("INSERT OR REPLACE INTO card_price_mapping(scryfall_id,tcgplayer_id,finishes_json,card_name,set_code,collector_number,resolved_at) VALUES(?,?,?,?,?,?,?)", (sid,local_tcg,"[]",None,None,None,datetime.now(timezone.utc).isoformat()))
            conn.commit()
            return {"scryfall_id":sid,"tcgplayer_id":local_tcg,"finishes":[],"name":None,"set":None,"collector_number":None}
        response = requests.get(f"https://api.scryfall.com/cards/{sid}", headers={"User-Agent": SCRYFALL_USER_AGENT, "Accept":"application/json"}, timeout=SCRYFALL_TIMEOUT)
        response.raise_for_status(); data=response.json()
        _upsert_card_metadata(conn,sid,data)
        tcg_id=_normalize_tcgplayer_id(data.get("tcgplayer_id")); finishes=data.get("finishes") if isinstance(data.get("finishes"),list) else []
        result={"scryfall_id":sid,"tcgplayer_id":tcg_id,"finishes":finishes,"name":data.get("name"),"set":data.get("set"),"collector_number":data.get("collector_number")}
        conn.execute("INSERT OR REPLACE INTO card_price_mapping(scryfall_id,tcgplayer_id,finishes_json,card_name,set_code,collector_number,resolved_at) VALUES(?,?,?,?,?,?,?)", (sid,tcg_id,json.dumps(finishes,separators=(",",":")),data.get("name"),data.get("set"),data.get("collector_number"),datetime.now(timezone.utc).isoformat()))
        conn.commit(); return result
    except Exception as exc:
        app.logger.warning("Scryfall mapping lookup failed for %s: %s", sid, exc); return empty
    finally:
        if own_conn: conn.close()


_AUTH_READY = False


def ensure_people_and_auth(conn: sqlite3.Connection, force: bool = False) -> None:
    """Create/upgrade auth + people tables. Runs once per process (not per request)."""
    global _AUTH_READY
    if _AUTH_READY and not force:
        return
    _ensure_people_and_auth(conn)
    _AUTH_READY = True


def _ensure_people_and_auth(conn: sqlite3.Connection) -> None:
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS people (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL COLLATE NOCASE UNIQUE, active INTEGER NOT NULL DEFAULT 1, is_public INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("""CREATE TABLE IF NOT EXISTS users (
        username TEXT PRIMARY KEY COLLATE NOCASE,
        password_hash TEXT NOT NULL,
        is_admin INTEGER NOT NULL DEFAULT 1,
        role TEXT NOT NULL DEFAULT 'admin',
        is_superadmin INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_login_at TEXT,
        person_id INTEGER REFERENCES people(id) ON DELETE SET NULL,
        scanner_vending_default INTEGER NOT NULL DEFAULT 1
    )""")
    for ddl in (
        "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'admin'",
        "ALTER TABLE users ADD COLUMN is_superadmin INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE users ADD COLUMN last_login_at TEXT",
        "ALTER TABLE users ADD COLUMN person_id INTEGER REFERENCES people(id) ON DELETE SET NULL",
        "ALTER TABLE users ADD COLUMN manager_username TEXT REFERENCES users(username) ON DELETE SET NULL",
        "ALTER TABLE people ADD COLUMN is_public INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN mfa_enabled INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN mfa_secret TEXT",
        "ALTER TABLE users ADD COLUMN mfa_recovery TEXT",
        "ALTER TABLE users ADD COLUMN mfa_recovery_version INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE users ADD COLUMN mfa_last_counter INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN mfa_enabled_at TEXT",
        "ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE users ADD COLUMN scanner_vending_default INTEGER NOT NULL DEFAULT 1",
    ):
        try: c.execute(ddl)
        except sqlite3.OperationalError: pass
    # Each login owns exactly one collection. SQLite cannot assign NEW values in
    # a BEFORE trigger, so AFTER triggers create a unique people row and write
    # its id back to the account. Setting person_id to NULL creates a replacement
    # collection rather than leaving an account unassigned.
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_person_id_unique ON users(person_id) WHERE person_id IS NOT NULL")
    c.execute("""
        CREATE TRIGGER IF NOT EXISTS users_ensure_collection_after_insert
        AFTER INSERT ON users
        WHEN NEW.person_id IS NULL
        BEGIN
            INSERT INTO people(name, active)
            VALUES (
                substr(NEW.username, 1, 60) || ' Collection (' || lower(hex(randomblob(8))) || ')',
                1
            );
            UPDATE users SET person_id=last_insert_rowid() WHERE rowid=NEW.rowid;
        END
    """)
    c.execute("""
        CREATE TRIGGER IF NOT EXISTS users_ensure_collection_after_unlink
        AFTER UPDATE OF person_id ON users
        WHEN NEW.person_id IS NULL
        BEGIN
            INSERT INTO people(name, active)
            VALUES (
                substr(NEW.username, 1, 60) || ' Collection (' || lower(hex(randomblob(8))) || ')',
                1
            );
            UPDATE users SET person_id=last_insert_rowid() WHERE rowid=NEW.rowid;
        END
    """)
    c.execute("""
        CREATE TRIGGER IF NOT EXISTS people_prevent_account_collection_delete
        BEFORE DELETE ON people
        WHEN EXISTS (SELECT 1 FROM users WHERE person_id=OLD.id)
        BEGIN
            SELECT RAISE(ABORT, 'Collection is assigned to an account and cannot be deleted');
        END
    """)
    # Remove the experimental join table from databases bootstrapped by an
    # earlier draft. users.person_id is the single account-to-collection link.
    c.execute("DROP TABLE IF EXISTS user_people")
    c.execute("UPDATE users SET role='admin' WHERE is_admin=1 AND (role IS NULL OR role='')")
    c.execute("UPDATE users SET role='vendor' WHERE is_admin=0 AND (role IS NULL OR role='')")
    c.execute("UPDATE users SET is_superadmin=1, is_admin=1, role='superadmin' WHERE is_superadmin=1")
    c.execute("""
        UPDATE users
        SET manager_username = (
            SELECT username FROM users WHERE is_superadmin=1 AND active=1
            ORDER BY created_at, username COLLATE NOCASE LIMIT 1
        )
        WHERE is_superadmin=0 AND manager_username IS NULL
    """)
    c.execute("""CREATE TABLE IF NOT EXISTS login_attempts (key TEXT PRIMARY KEY, first_attempt REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, blocked_until REAL NOT NULL DEFAULT 0)""")
    c.execute("""CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)""")

    # Seed the people table once. Do not re-create deleted people on later requests.
    bootstrapped = c.execute("SELECT value FROM app_state WHERE key='people_bootstrapped'").fetchone()
    if not bootstrapped:
        try: existing=[r[0] for r in c.execute("SELECT DISTINCT IFNULL(owner,'Me') FROM inventory WHERE TRIM(IFNULL(owner,''))<>''").fetchall()]
        except sqlite3.Error: existing=[]
        for name in existing + ["Me", "Trade Binder", "Friend"]:
            clean=str(name).strip()
            if clean: c.execute("INSERT OR IGNORE INTO people(name,active) VALUES(?,1)",(clean[:100],))
        c.execute("INSERT OR REPLACE INTO app_state(key,value) VALUES('people_bootstrapped','1')")

    user_count=c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if user_count==0 and ADMIN_INITIAL_PASSWORD:
        c.execute("INSERT INTO users(username,password_hash,is_admin,role,is_superadmin,active) VALUES(?,?,?,?,?,1)",(ADMIN_USERNAME,generate_password_hash(ADMIN_INITIAL_PASSWORD),1,"superadmin",1))

    # If an older database has admins but no superadmin, promote the configured
    # ADMIN_USERNAME, otherwise the oldest active admin. This establishes the
    # main/highest-power account without changing other users.
    super_count=c.execute("SELECT COUNT(*) FROM users WHERE is_superadmin=1 AND active=1").fetchone()[0]
    if super_count == 0:
        candidate=c.execute("SELECT username FROM users WHERE active=1 AND is_admin=1 AND username=? ORDER BY rowid LIMIT 1", (ADMIN_USERNAME,)).fetchone()
        if not candidate:
            candidate=c.execute("SELECT username FROM users WHERE active=1 AND is_admin=1 ORDER BY rowid LIMIT 1").fetchone()
        if candidate:
            c.execute("UPDATE users SET is_superadmin=1, is_admin=1, role='superadmin' WHERE username=?", (candidate[0],))

    if VENDOR_USERNAME and VENDOR_INITIAL_PASSWORD:
        exists=c.execute("SELECT username FROM users WHERE username=?",(VENDOR_USERNAME,)).fetchone()
        if not exists:
            c.execute("INSERT INTO users(username,password_hash,is_admin,role,is_superadmin,active) VALUES(?,?,?,?,?,1)",(VENDOR_USERNAME,generate_password_hash(VENDOR_INITIAL_PASSWORD),0,"vendor",0))

    # Backfill every legacy account without changing any existing assignment.
    # The update trigger supplies a fresh, unique collection for each NULL link.
    c.execute("UPDATE users SET person_id=NULL WHERE person_id IS NULL")
    conn.commit()


def active_people(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM people WHERE active=1 ORDER BY name COLLATE NOCASE").fetchall()]

def env_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() not in {"", "0", "false", "no", "off"}



def safe_next_url(value: str) -> str:
    # Browsers read "\\" as "/", so "/\\host" would leave this site.
    value = str(value or "").strip().replace("\\", "")
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc or not value.startswith("/") or value.startswith("//"):
        return ""
    return value



def ensure_csrf_token() -> str:
    token = str(session.get("csrf_token") or "").strip()
    if not token:
        token = token_urlsafe(32); session["csrf_token"] = token
    return token


def csrf_valid() -> bool:
    expected = str(session.get("csrf_token") or "")
    supplied = request.headers.get("X-CSRFToken") or request.form.get("csrf_token") or ""
    return bool(expected and supplied and hmac.compare_digest(expected, supplied))


def client_ip() -> str:
    return str(request.remote_addr or "unknown")[:100]


def login_rate_key(username: str) -> str:
    return f"{client_ip()}|{username.strip().lower()[:150]}"


def _account_rate_key(username: str) -> str:
    """One key per username, shared by every source address."""
    return f"acct:{username.strip().lower()[:150]}"


def check_login_rate_limits(username: str) -> tuple[bool, str]:
    now = time.time()
    keys = [f"ip:{client_ip()}", f"user:{login_rate_key(username)}", _account_rate_key(username)]

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_auth import check_login_rate_limits as pg_check

        allowed = pg_check(keys, now)
        return (
            (True, "")
            if allowed
            else (False, "Too many failed login attempts. Please wait and try again.")
        )

    conn = connect_inventory()
    try:
        for key in keys:
            row = conn.execute(
                "SELECT blocked_until FROM login_attempts WHERE key=?",
                (key,),
            ).fetchone()
            if row and float(row[0] or 0) > now:
                return False, "Too many failed login attempts. Please wait and try again."
    finally:
        conn.close()

    return True, ""


def record_failed_login(username: str) -> None:
    now = time.time()
    # (key, attempts allowed before the pause): per address, per address+username,
    # and per username across all addresses.
    limits = [
        (f"ip:{client_ip()}", LOGIN_MAX_ATTEMPTS),
        (f"user:{login_rate_key(username)}", LOGIN_MAX_ATTEMPTS),
        (_account_rate_key(username), LOGIN_ACCOUNT_MAX_ATTEMPTS),
    ]

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_auth import record_failed_login as pg_record

        for key, limit in limits:
            pg_record(
                [key],
                now,
                LOGIN_WINDOW_MINUTES * 60,
                limit,
                LOGIN_LOCKOUT_MINUTES * 60,
            )
        return

    conn = connect_inventory()
    try:
        for key, limit in limits:
            row = conn.execute(
                "SELECT first_attempt,attempts FROM login_attempts WHERE key=?",
                (key,),
            ).fetchone()

            if not row or now - float(row[0]) > LOGIN_WINDOW_MINUTES * 60:
                first, attempts = now, 1
            else:
                first, attempts = float(row[0]), int(row[1]) + 1

            blocked = (
                now + LOGIN_LOCKOUT_MINUTES * 60
                if attempts >= limit else 0
            )

            conn.execute(
                """
                INSERT INTO login_attempts
                    (key,first_attempt,attempts,blocked_until)
                VALUES (?,?,?,?)
                ON CONFLICT(key) DO UPDATE SET
                    first_attempt=excluded.first_attempt,
                    attempts=excluded.attempts,
                    blocked_until=excluded.blocked_until
                """,
                (key, first, attempts, blocked),
            )

        conn.execute(
            "DELETE FROM login_attempts WHERE first_attempt<?",
            (now - 86400,),
        )
        conn.commit()
    finally:
        conn.close()


def clear_login_failures(username: str) -> None:
    keys = [f"ip:{client_ip()}", f"user:{login_rate_key(username)}", _account_rate_key(username)]

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_auth import clear_login_failures as pg_clear

        pg_clear(keys)
        return

    conn = connect_inventory()
    try:
        conn.execute(
            "DELETE FROM login_attempts WHERE key IN (?,?,?)",
            tuple(keys),
        )
        conn.commit()
    finally:
        conn.close()


def current_user() -> sqlite3.Row | None:
    """Resolve the logged-in user once per request (cached on flask.g)."""
    username = str(session.get("username") or "").strip()
    cached = getattr(g, "_current_user", None)
    if cached is not None and cached[0] == username:
        return cached[1]
    user = _load_current_user(username)
    g._current_user = (username, user)
    return user


def _load_current_user(username: str) -> sqlite3.Row | None:
    if not username:
        return None

    try:
        if DATABASE_BACKEND == "postgres":
            from postgres.postgres_auth import load_current_user

            user = load_current_user(username)
        else:
            conn = connect_inventory()
            try:
                ensure_people_and_auth(conn)
                user = conn.execute(
                    """
                    SELECT u.username, u.password_hash, u.is_admin, u.role,
                           u.is_superadmin, u.active, u.created_at,
                           u.last_login_at, u.person_id, u.manager_username,
                           u.mfa_enabled, u.session_version,
                           u.scanner_vending_default,
                           p.name AS person_name, p.is_public AS collection_is_public
                    FROM users u
                    LEFT JOIN people p ON p.id = u.person_id
                    WHERE u.username = ?
                    """,
                    (username,),
                ).fetchone()
            finally:
                conn.close()
    except Exception:
        app.logger.exception("Could not load the current user")
        return None

    if not user or not int(user["active"]):
        session.clear()
        return None

    is_admin = bool(
        int(user["is_admin"])
        or str(user["role"]).lower() in {"admin", "superadmin"}
        or int(user["is_superadmin"])
    )
    if not _session_is_current(user, is_admin):
        session.clear()
        return None
    session["is_admin"] = is_admin
    session["is_superadmin"] = bool(
        int(user["is_superadmin"])
        or str(user["role"]).lower() == "superadmin"
    )
    return user


def _session_now() -> float:
    return time.time()


def _row_int(row, key: str, default: int) -> int:
    try:
        return int(row[key])
    except (KeyError, IndexError, TypeError, ValueError):
        return default


def _session_is_current(user, is_admin: bool) -> bool:
    """Reject a session that was revoked, or has run past its idle or absolute limit."""
    now = _session_now()
    version = _row_int(user, "session_version", 1)
    if "sv" not in session:
        # Issued before sessions could be revoked: adopt it now. From here on it
        # can be revoked and is subject to the limits below.
        session["sv"] = version
    else:
        try:
            if int(session.get("sv")) != version:
                return False
        except (TypeError, ValueError):
            return False
    try:
        auth_at = int(session.get("auth_at", now))
        last_seen = int(session.get("last_seen", now))
    except (TypeError, ValueError):
        return False
    idle_hours, absolute_hours = (
        (ADMIN_SESSION_LIFETIME_HOURS, ADMIN_SESSION_ABSOLUTE_HOURS)
        if is_admin else (SESSION_LIFETIME_HOURS, SESSION_ABSOLUTE_HOURS)
    )
    if now - auth_at > absolute_hours * 3600 or now - last_seen > idle_hours * 3600:
        return False
    session.setdefault("auth_at", int(now))
    if "last_seen" not in session or now - last_seen >= 30:
        session["last_seen"] = int(now)
    return True


def revoke_sessions(username: str) -> None:
    """Sign an account out everywhere: every session issued so far stops working."""
    _mfa_update(
        f"UPDATE {_account_table('users')} SET session_version = session_version + 1 "
        f"WHERE lower(username)=lower(?)",
        (username,),
    )


def refresh_own_session_version(username: str) -> None:
    """After changing your own credentials, keep THIS browser signed in.

    Other sessions stay revoked; this one adopts the new version. The absolute
    expiry time is not touched.
    """
    conn = _account_connection()
    try:
        row = conn.execute(
            f"SELECT session_version FROM {_account_table('users')} WHERE lower(username)=lower(?)",
            (username,),
        ).fetchone()
    finally:
        conn.close()
    if row:
        session["sv"] = int(row[0])


def current_admin() -> str | None:
    user = current_user()
    return str(user["username"]) if user and (int(user["is_admin"]) or int(user["is_superadmin"]) or str(user["role"]).lower() in {"admin", "superadmin"}) else None


def is_superadmin_user(user: sqlite3.Row | None) -> bool:
    return bool(user and (int(user["is_superadmin"]) or str(user["role"]).lower() == "superadmin"))


def is_admin_user(user: sqlite3.Row | None) -> bool:
    return bool(user and (
        int(user["is_admin"]) or int(user["is_superadmin"])
        or str(user["role"]).lower() in {"admin", "superadmin"}
    ))


def _account_table(name: str) -> str:
    return f"app.{name}" if DATABASE_BACKEND == "postgres" else name


def _account_connection():
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        return connect_app_database()
    conn = connect_inventory()
    ensure_people_and_auth(conn)
    return conn


# ------------------------------------------------------------------ audit log
_AUDIT_LOGGER = logging.getLogger("cardscanner.audit")
_audit_sqlite_ready: set[str] = set()
_audit_last_prune = 0.0
_audit_prune_lock = threading.Lock()


def _audit_key() -> bytes:
    secret = os.environ.get("AUDIT_HMAC_KEY", "").strip() or SESSION_SECRET
    return audit.key_bytes(secret)


def _audit_connection():
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        return connect_app_database()
    conn = sqlite3.connect(DB_INV, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    if str(DB_INV) not in _audit_sqlite_ready:
        audit.ensure_sqlite_schema(conn)
        _audit_sqlite_ready.add(str(DB_INV))
    return conn


def _audit_context() -> tuple[str | None, str | None]:
    if not request:
        return None, None
    return client_ip(), request.headers.get("User-Agent", "")


def _audit_fallback(event: str, outcome: str, actor, target, details) -> None:
    """Last resort when the database cannot take the record: one JSON line, nothing secret."""
    ip, agent = _audit_context() if request else (None, None)
    line = json.dumps({
        "event": audit.clean(event, 60), "outcome": audit.clean(outcome, 20),
        "actor": audit.clean(actor) or None, "target": audit.clean(target) or None,
        "ip": audit.clean(ip, 64) or None, "details": json.loads(audit.clean_details(details)),
    }, sort_keys=True)
    _AUDIT_LOGGER.warning("AUDIT-FALLBACK %s", line)


def audit_event(event: str, outcome: str = "success", *, actor=None, target=None, details=None) -> bool:
    """Record one security event. Never raises; returns False if the database write failed."""
    try:
        ip, agent = _audit_context()
        conn = _audit_connection()
        try:
            audit.record(conn, postgres=(DATABASE_BACKEND == "postgres"), key=_audit_key(),
                         event=event, outcome=outcome, actor=actor, target=target,
                         ip=ip, agent=agent, details=details)
        finally:
            conn.close()
    except Exception as exc:  # the message may hold SQL text, so log only the type
        _AUDIT_LOGGER.error("Audit log write failed (%s)", type(exc).__name__)
        _audit_fallback(event, outcome, actor, target, details)
        return False
    _audit_maybe_prune()
    return True


def _audit_maybe_prune() -> None:
    global _audit_last_prune
    if AUDIT_RETENTION_DAYS <= 0 or time.time() - _audit_last_prune < 3600:
        return
    if not _audit_prune_lock.acquire(blocking=False):
        return
    try:
        _audit_last_prune = time.time()
        postgres = DATABASE_BACKEND == "postgres"
        conn = _audit_connection()
        try:
            removed, top = audit.prune(conn, postgres=postgres, days=AUDIT_RETENTION_DAYS)
        finally:
            conn.close()
        if removed:
            audit_event("audit_pruned", actor="system", details={"removed": removed, "through_id": top, "reason": f"older than {AUDIT_RETENTION_DAYS} days"})
    except Exception as exc:
        _AUDIT_LOGGER.error("Audit retention failed (%s)", type(exc).__name__)
    finally:
        _audit_prune_lock.release()


def _audit_target_for(username: str) -> str:
    """The real account name if it exists, otherwise a non-reversible stand-in.

    Mistyped usernames are often passwords, so unknown names are never stored.
    """
    name = " ".join(str(username or "").split())[:150]
    try:
        user = _load_login_user(name) if name else None
    except Exception:
        user = None
    if user:
        return str(user["username"])
    return audit.fingerprint(_audit_key(), name)


def _account_state_fingerprint(value) -> str:
    """Keyed in-memory comparison token for sensitive account state; never persisted."""
    payload = str(value or "").encode("utf-8")
    return audit.keyed_hmac_sha256(_audit_key(), payload)


def _account_snapshot(username: str) -> dict | None:
    """Security-relevant account state, held in memory only, to work out what a request changed."""
    username = " ".join(str(username or "").split())[:150]
    if not username:
        return None
    users, people = _account_table("users"), _account_table("people")
    conn = _account_connection()
    try:
        row = conn.execute(
            f"""SELECT u.username, u.active, u.role, u.is_admin, u.is_superadmin,
                       u.manager_username, u.person_id, u.password_hash, u.mfa_enabled,
                       u.mfa_recovery, u.session_version, u.scanner_vending_default, p.is_public
                FROM {users} u LEFT JOIN {people} p ON p.id = u.person_id
                WHERE lower(u.username) = lower(?)""",
            (username,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {
        "username": str(row["username"]),
        "active": bool(row["active"]),
        "role": str(row["role"] or "").lower(),
        "manager": str(row["manager_username"] or ""),
        "person_id": row["person_id"],
        "pw": _account_state_fingerprint(row["password_hash"]),
        "mfa": bool(row["mfa_enabled"]),
        "recovery": _account_state_fingerprint(row["mfa_recovery"]),
        "sv": _row_int(row, "session_version", 1),
        "scanner_vending_default": bool(row["scanner_vending_default"]),
        "public": None if row["is_public"] is None else bool(row["is_public"]),
    }


def _d_create(b, a, ctx):
    if b is None and a:
        return [("account_created", "success", {"role": a["role"]})]
    return [("account_create", "failure", {})]


def _d_delete(b, a, ctx):
    if b and not a:
        return [("account_deleted", "success", {})]
    return [("account_delete", "failure", {})]


def _d_toggle(b, a, ctx):
    if b and a and b["active"] != a["active"]:
        return [("account_activated" if a["active"] else "account_deactivated", "success", {"sessions_revoked": not a["active"]})]
    return [("account_status_change", "failure", {})]


def _d_pw_reset(b, a, ctx):
    if b and a and b["pw"] != a["pw"]:
        return [("password_reset_by_admin", "success", {"sessions_revoked": True})]
    return [("password_reset", "failure", {})]


def _d_rename(b, a, ctx):
    if b and not a:
        return [("account_renamed", "success", {"new_username": ctx.get("new_username", "")})]
    return [("account_rename", "failure", {})]


def _d_role(b, a, ctx):
    if b and a and b["role"] != a["role"]:
        return [("role_changed", "success", {"old_role": b["role"], "new_role": a["role"], "sessions_revoked": True})]
    return [("role_change", "failure", {})]


def _d_manager(b, a, ctx):
    if b and a and b["manager"] != a["manager"]:
        return [("account_manager_changed", "success", {"old_manager": b["manager"], "new_manager": a["manager"]})]
    return [("manager_change", "failure", {})]


def _d_person(b, a, ctx):
    if b and a and b["person_id"] != a["person_id"]:
        return [("account_person_assigned", "success", {"old_person_id": b["person_id"] or 0, "new_person_id": a["person_id"] or 0})]
    return [("person_assignment_change", "failure", {})]


def _d_mfa_reset(b, a, ctx):
    if b and a and b["mfa"] and not a["mfa"]:
        return [("mfa_reset", "success", {"sessions_revoked": True})]
    return [("mfa_reset_attempt", "failure", {})]


def _d_mfa_enable(b, a, ctx):
    if b and a and not b["mfa"] and a["mfa"]:
        return [("mfa_enabled", "success", {"sessions_revoked": True})]
    return [("mfa_enable", "failure", {})]


def _d_mfa_disable(b, a, ctx):
    if b and a and b["mfa"] and not a["mfa"]:
        return [("mfa_disabled", "success", {"sessions_revoked": True})]
    return [("mfa_disable", "failure", {})]


def _d_recovery(b, a, ctx):
    if b and a and b["recovery"] != a["recovery"]:
        return [("mfa_recovery_codes_regenerated", "success", {"sessions_revoked": True})]
    return [("mfa_recovery_regenerate", "failure", {})]


def _d_pw_change(b, a, ctx):
    if b and a and b["pw"] != a["pw"]:
        return [("password_changed", "success", {"sessions_revoked": True})]
    return [("password_change", "failure", {})]


def _d_sessions(b, a, ctx):
    if b and a and a["sv"] > b["sv"]:
        return [("sessions_revoked", "success", {})]
    return [("session_revoke", "failure", {})]


def _d_visibility(b, a, ctx):
    if b and a and b["public"] != a["public"]:
        return [("collection_visibility_changed", "success", {"visibility": "public" if a["public"] else "private"})]
    return [("collection_visibility_change", "failure", {"reason": "no change"})]


def _d_scanner_vending_default(b, a, ctx):
    if b and a and b["scanner_vending_default"] != a["scanner_vending_default"]:
        return [(
            "scanner_vending_default_changed",
            "success",
            {"enabled": a["scanner_vending_default"]},
        )]
    return [("scanner_vending_default_change", "failure", {"reason": "no change"})]


def _audit_subject(kind: str, kwargs: dict) -> str:
    if kind == "route":
        return str(kwargs.get("username") or "")
    if kind == "form":
        return str(request.form.get("username") or "")
    if kind == "pending":
        pending = _mfa_pending("setup")
        return str(pending["u"]) if pending else ""
    return str(session.get("username") or "")


# action -> (who the change is about, how to read what happened)
AUDIT_ACTIONS = {
    "account_create": ("form", _d_create),
    "account_delete": ("route", _d_delete),
    "account_toggle": ("route", _d_toggle),
    "password_reset": ("route", _d_pw_reset),
    "account_rename": ("route", _d_rename),
    "role_change": ("route", _d_role),
    "manager_change": ("route", _d_manager),
    "person_assign": ("route", _d_person),
    "mfa_reset": ("route", _d_mfa_reset),
    "mfa_enable": ("self", _d_mfa_enable),
    "mfa_enable_signin": ("pending", _d_mfa_enable),
    "mfa_disable": ("self", _d_mfa_disable),
    "mfa_recovery": ("self", _d_recovery),
    "password_change": ("self", _d_pw_change),
    "sessions_revoke": ("self", _d_sessions),
    "visibility": ("self", _d_visibility),
    "scanner_vending_default": ("self", _d_scanner_vending_default),
}


def _audit_unavailable():
    session.pop("_flashes", None)
    return (
        "The audit log is unavailable, so this action could not be completed safely. "
        "Check the database and the application log, then try again.",
        503,
    )


def audited(action: str):
    """Record what a request changed, working it out from before/after account state.

    The same hook serves SQLite and PostgreSQL, and records only changes that
    really happened (everything else is logged as a failed attempt).
    """
    kind, derive = AUDIT_ACTIONS[action]

    def decorate(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            subject = _audit_subject(kind, kwargs)
            actor_user = current_user()
            actor = str(actor_user["username"]) if actor_user else subject
            try:
                before = _account_snapshot(subject)
            except Exception as exc:
                _AUDIT_LOGGER.error("Audit pre-check failed (%s)", type(exc).__name__)
                if AUDIT_FAILURE_MODE == "closed":
                    return _audit_unavailable()
                before = None
            ctx = {"new_username": " ".join(str(request.form.get("new_username") or "").split())[:150]}
            response = view(*args, **kwargs)
            ok = True
            try:
                after = _account_snapshot(subject)
                target = (before or after or {}).get("username") or _audit_target_for(subject)
                for event, outcome, details in derive(before, after, ctx):
                    ok = audit_event(event, outcome, actor=actor, target=target, details=details) and ok
            except Exception as exc:
                _AUDIT_LOGGER.error("Audit recording failed (%s)", type(exc).__name__)
                ok = False
            if not ok and AUDIT_FAILURE_MODE == "closed":
                return _audit_unavailable()
            return response
        return wrapped
    return decorate


def _managed_usernames(user) -> set[str]:
    if not user:
        return set()
    root = str(user["username"])
    if is_superadmin_user(user):
        conn = _account_connection()
        try:
            rows = conn.execute(f"SELECT username FROM {_account_table('users')}").fetchall()
            return {str(row["username"]) for row in rows} | {root}
        finally:
            conn.close()
    if not is_admin_user(user):
        return {root}
    conn = _account_connection()
    try:
        rows = conn.execute(
            f"""SELECT username FROM {_account_table('users')}
                WHERE lower(manager_username)=lower(?)
                  AND lower(role) IN ('user', 'member')""",
            (root,),
        ).fetchall()
        return {root} | {str(row["username"]) for row in rows}
    finally:
        conn.close()


def _manageable_person_ids(user=None) -> set[int]:
    user = user or current_user()
    if not user:
        return set()
    conn = _account_connection()
    try:
        if is_superadmin_user(user):
            rows = conn.execute(f"SELECT id FROM {_account_table('people')}").fetchall()
            return {int(row["id"]) for row in rows}
        username = str(user["username"] or "")
        if is_admin_user(user):
            rows = conn.execute(
                f"""SELECT person_id FROM {_account_table('users')}
                    WHERE person_id IS NOT NULL
                      AND (
                        lower(username)=lower(?)
                        OR (
                          lower(manager_username)=lower(?)
                          AND lower(role) IN ('user', 'member')
                        )
                      )""",
                (username, username),
            ).fetchall()
        else:
            rows = conn.execute(
                f"""SELECT person_id FROM {_account_table('users')}
                    WHERE lower(username)=lower(?) AND person_id IS NOT NULL""",
                (username,),
            ).fetchall()
        return {
            int(row["person_id"])
            for row in rows
            if row["person_id"] is not None
        }
    finally:
        conn.close()


def _can_manage_person_name(person_name: str, user=None) -> bool:
    name = " ".join(str(person_name or "").strip().split())
    user = user or current_user()
    if not name or not user:
        return False
    if is_superadmin_user(user):
        return True
    manageable_ids = _manageable_person_ids(user)
    if not manageable_ids:
        return False
    conn = _account_connection()
    try:
        row = conn.execute(
            f"SELECT id FROM {_account_table('people')} WHERE lower(name)=lower(?)",
            (name,),
        ).fetchone()
        return bool(row and int(row["id"]) in manageable_ids)
    finally:
        conn.close()


def _inventory_row_for_write(item_id: int):
    conn = _account_connection()
    try:
        game_filter = " AND game_id='mtg'" if DATABASE_BACKEND == "postgres" else ""
        return conn.execute(
            f"""SELECT owner FROM {_account_table('inventory')}
                WHERE id=?{game_filter}""",
            (item_id,),
        ).fetchone()
    finally:
        conn.close()


def _can_manage_inventory_row(item_id: int, user=None) -> bool:
    row = _inventory_row_for_write(item_id)
    return bool(row and _can_manage_person_name(str(row["owner"] or ""), user))


def _editable_deck_ids(user=None) -> set[int]:
    """Return deck IDs whose owner belongs to this account's editable collections."""
    editable_names = {name.casefold() for name in _accessible_person_names(user)}
    if not editable_names:
        return set()
    conn = _account_connection()
    try:
        rows = conn.execute(
            f"SELECT id, person_name FROM {_account_table('decklists')}"
        ).fetchall()
        return {
            int(row["id"]) for row in rows
            if str(row["person_name"] or "").casefold() in editable_names
        }
    finally:
        conn.close()


def _can_manage_deck(deck_id: int, user=None) -> bool:
    user = user or current_user()
    conn = _account_connection()
    try:
        row = conn.execute(
            f"SELECT person_name FROM {_account_table('decklists')} WHERE id=?",
            (deck_id,),
        ).fetchone()
        person_name = str(row["person_name"] or "") if row else ""
    finally:
        conn.close()
    if row is None:
        return False
    if is_superadmin_user(user):
        return True
    return bool(person_name and _can_manage_person_name(person_name, user))


def _can_manage_user_account(username: str, actor=None) -> bool:
    actor = actor or current_user()
    if not actor:
        return False
    if is_superadmin_user(actor):
        return True
    if not is_admin_user(actor):
        return False
    conn = _account_connection()
    try:
        target = conn.execute(
            f"SELECT role, manager_username FROM {_account_table('users')} WHERE lower(username)=lower(?)",
            (str(username or ""),),
        ).fetchone()
        return bool(
            target
            and str(target["role"] or "").lower() in {"user", "member"}
            and str(target["manager_username"] or "").casefold()
                == str(actor["username"] or "").casefold()
        )
    finally:
        conn.close()


def _person_name_by_id(person_id: int) -> str:
    conn = _account_connection()
    try:
        row = conn.execute(
            f"SELECT name FROM {_account_table('people')} WHERE id=?",
            (person_id,),
        ).fetchone()
        return str(row["name"] or "") if row else ""
    finally:
        conn.close()


def _accessible_person_names(user=None) -> list[str]:
    """Return only collection names this account is allowed to manage."""
    user = user or current_user()
    if not user:
        return []
    ids = _manageable_person_ids(user)
    if not ids:
        return []
    conn = _account_connection()
    try:
        marks = ", ".join("?" for _ in ids)
        active_clause = "active IS TRUE" if DATABASE_BACKEND == "postgres" else "active=1"
        rows = conn.execute(
            f"SELECT name FROM {_account_table('people')} WHERE {active_clause} AND id IN ({marks}) ORDER BY lower(name)",
            list(ids),
        ).fetchall()
        return [str(row["name"]) for row in rows]
    finally:
        conn.close()



def _public_person_names() -> list[str]:
    """Return active collections whose owners opted into public card viewing."""
    conn = _account_connection()
    try:
        active_clause = "active IS TRUE" if DATABASE_BACKEND == "postgres" else "active=1"
        public_clause = "is_public IS TRUE" if DATABASE_BACKEND == "postgres" else "is_public=1"
        rows = conn.execute(
            f"""
            SELECT name FROM {_account_table('people')}
            WHERE {active_clause} AND {public_clause}
            ORDER BY lower(name)
            """
        ).fetchall()
        return [str(row["name"]) for row in rows]
    finally:
        conn.close()


def _effective_inventory_owner(
    user=None,
    requested_owner: str = "",
    *,
    owner_explicit: bool = False,
    include_public: bool = False,
) -> str | list[str]:
    """Resolve readable owners without changing any collection write permissions."""
    user = user or current_user()
    if not user:
        return "__no_assigned_collection__"
    requested = " ".join(str(requested_owner or "").strip().split())
    if is_superadmin_user(user):
        return requested

    manageable = _accessible_person_names(user)
    manageable_by_key = {name.casefold(): name for name in manageable}
    public_names = _public_person_names() if include_public else []
    public_by_key = {name.casefold(): name for name in public_names}
    own = str(user["person_name"] or "").strip()

    if requested:
        selected_managed = manageable_by_key.get(requested.casefold())
        selected_public = public_by_key.get(requested.casefold())
        if selected_managed:
            if include_public:
                return list(dict.fromkeys([selected_managed, *public_names]))
            return selected_managed
        if selected_public:
            # Choosing one public collection narrows the owner filter to that
            # collection; the public toggle remains enabled for future changes.
            return selected_public
        if is_admin_user(user):
            selected = manageable_by_key.get(own.casefold()) if own else None
            if not selected and manageable:
                selected = sorted(manageable, key=str.casefold)[0]
            if selected:
                if include_public:
                    return list(dict.fromkeys([selected, *public_names]))
                return selected
        return "__no_assigned_collection__"

    if is_admin_user(user):
        if owner_explicit:
            base = manageable
        else:
            selected = manageable_by_key.get(own.casefold()) if own else None
            base = [selected] if selected else sorted(manageable, key=str.casefold)[:1]
    else:
        base = [manageable_by_key[own.casefold()]] if own and own.casefold() in manageable_by_key else []

    if include_public:
        return list(dict.fromkeys([*base, *public_names])) or ["__no_assigned_collection__"]
    if owner_explicit:
        return manageable or ["__no_assigned_collection__"]
    return base[0] if base else "__no_assigned_collection__"


def _can_manage_inventory_rows(item_ids, user=None) -> bool:
    cleaned = []
    for raw in item_ids or []:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0 and value not in cleaned:
            cleaned.append(value)
    if not cleaned:
        return False
    user = user or current_user()
    if is_superadmin_user(user):
        return True
    conn = _account_connection()
    try:
        marks = ", ".join("?" for _ in cleaned)
        game_filter = " AND game_id='mtg'" if DATABASE_BACKEND == "postgres" else ""
        rows = conn.execute(
            f"SELECT DISTINCT owner FROM {_account_table('inventory')} "
            f"WHERE id IN ({marks}){game_filter}",
            cleaned,
        ).fetchall()
    finally:
        conn.close()
    # Missing and other-game IDs are ignored by the bulk updater. Authorize
    # every existing MTG row, but preserve its no-op behavior for empty matches.
    owners = {str(row["owner"] or "") for row in rows}
    return not owners or all(_can_manage_person_name(owner, user) for owner in owners)


def _can_access_deck(deck_id: int, user=None) -> bool:
    """Allow access only to decks owned by this account or its managed Users."""
    return _can_manage_deck(deck_id, user)


def collection_access_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            if request.path.startswith("/api/") or request.method != "GET":
                return jsonify({"success": False, "error": "Login required"}), 401
            return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
        role = str(user["role"] or "").lower()
        if role not in {"user", "member", "admin", "superadmin"} and not is_superadmin_user(user):
            if request.path.startswith("/api/") or request.method != "GET":
                return jsonify({"success": False, "error": "Collection access required"}), 403
            return render_template("login.html", next_url="", error="Collection access required."), 403
        return view(*args, **kwargs)
    return wrapped


def superadmin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            if request.path.startswith("/api/") or request.method != "GET":
                return jsonify({"success": False, "error": "Login required"}), 401
            return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
        if not is_superadmin_user(user):
            if request.path.startswith("/api/") or request.method != "GET":
                return jsonify({"success": False, "error": "Superadmin access required"}), 403
            return render_template("login.html", next_url="", error="Superadmin access required."), 403
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            if request.path.startswith("/api/") or request.method != "GET":
                return jsonify({"success": False, "error": "Login required"}), 401
            return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
        role = str(user["role"] or "").lower()
        collection_endpoints = {
            "index", "manual_add", "search_suggest",
            "api_card_info", "api_card_rulings",
            "set_counts", "update_inventory", "bulk_update_inventory",
            "move_quantity", "delete_item", "import_csv", "export_csv",
            "export_manabox_csv", "decks_page", "decks_import",
            "update_deck_settings", "update_deck_cover", "deck_view",
            "edit_deck_card", "add_deck_card", "delete_deck_card",
            "assign_free_to_deck", "move_inventory_to_deck", "delete_deck",
            "deck_missing_csv", "bulk_update_deck_cards", "deck_proxy_csv",
        }
        if not is_admin_user(user) and not (
            role in {"user", "member"} and request.endpoint in collection_endpoints
        ) and not (role == "vendor" and request.endpoint == "index"):
            if request.path.startswith("/api/") or request.method != "GET":
                return jsonify({"success": False, "error": "Administrator access required"}), 403
            return render_template("login.html", next_url="", error="Administrator access required."), 403
        return view(*args, **kwargs)
    return wrapped


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            if request.path.startswith("/api/"):
                return jsonify({"success": False, "error": "Login required"}), 401
            return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
        return view(*args, **kwargs)
    return wrapped


def vendor_or_admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            if request.method != "GET":
                return jsonify({"success": False, "error": "Login required"}), 401
            return redirect(url_for("login", next=request.full_path if request.query_string else request.path))
        role = str(user["role"] or "").lower()
        if (
            int(user["is_admin"])
            or role == "vendor"
            or (request.endpoint == "api_price_history" and role in {"user", "member"})
        ):
            return view(*args, **kwargs)
        return render_template("login.html", next_url="", error="Vendor access required."), 403
    return wrapped


@app.context_processor
def inject_security_context():
    user = current_user()
    # The public site key is the only Turnstile value templates ever see.
    show_widget = TURNSTILE_CONFIG.enabled and (not user or request.path == "/login")
    g.turnstile_widget = bool(show_widget)
    return {
        "csrf_token": ensure_csrf_token(),
        "current_user": user,
        "turnstile_site_key": TURNSTILE_CONFIG.site_key if show_widget else "",
        "notifications_enabled": DATABASE_BACKEND == "postgres",
    }


@app.before_request
def security_gate():
    # PostgreSQL mode exposes only routes with explicit database support.
    if DATABASE_BACKEND == "postgres":
        if TRUSTED_HOSTS:
            host = str(request.host.split(":", 1)[0]).lower()
            if host not in TRUSTED_HOSTS:
                return "Bad Request", 400

        path = request.path

        # login_post and the sign-in second-step pages validate their own CSRF token.
        if request.endpoint == "login_post" or request.endpoint in MFA_PRE_AUTH_ENDPOINTS:
            return None

        # Logout is part of the authentication slice, and remains CSRF-protected.
        if request.endpoint == "logout":
            if not csrf_valid():
                return "CSRF validation failed", 400
            return None

        if request.endpoint == "login" or path.startswith("/static/"):
            return None

        # Deck pages use PostgreSQL read helpers. Cover files are validated
        # generated filenames and are served read-only.
        if request.endpoint in {
            "preferences_page",
            "account_mfa_setup",
            "audit_page",
            "notifications_page",
            "api_notifications",
            "api_notifications_unread_count",
            "server_info_page",
            "analytics_page",
            "search_guide",
            "index",
            "decks_page",
            "deck_view",
            "deck_cover_file",
            "vending_view",
            "vending_export_csv",
            "vending_labels",
            "export_csv",
            "export_manabox_csv",
        } and request.method == "GET":
            return None

        # The PostgreSQL-backed admin page is read-only except for its
        # separately gated manual-add and alias operations.
        if request.endpoint == "admin_page" and request.method == "GET":
            return None

        # Card details and catalog search have PostgreSQL query implementations.
        if request.endpoint in {
            "api_card_info",
            "api_card_rulings",
            "catalog_search",
            "catalog_suggest",
            "search_suggest",
            "scanner_desktop_download",
            "scanner_mobile_index",
            "scanner_mobile_asset",
            "api_scanner_mobile_options",
            "api_scanner_mobile_search",
            "api_scanner_mobile_price",
            "api_scanner_client_data_manifest",
            "api_scanner_client_data_download",
            "api_health",
            "api_version",
            "api_price_history",
            "analytics_history_api",
            "deck_missing_csv",
            "deck_proxy_csv",
        } and request.method == "GET":
            return None

        # Alias listing is a supported read-only admin operation.
        if request.endpoint == "list_aliases" and request.method == "GET":
            return None

        # Only these specific writes are enabled. Their route decorators
        # still enforce admin authorization.
        write_methods = {
            "add_alias": "POST",
            "delete_alias": "DELETE",
            "manual_add": "POST",
            "add_person": "POST",
            "rename_person": "POST",
            "toggle_person": "POST",
            "delete_person": "POST",
            "add_user": "POST",
            "assign_user_person": "POST",
            "toggle_user": "POST",
            "admin_reset_user_password": "POST",
            "rename_user": "POST",
            "change_user_role": "POST",
            "delete_user": "POST",
            "set_collection_visibility": "POST",
            "set_scanner_vending_default": "POST",
            "account_mfa_enable": "POST",
            "account_mfa_disable": "POST",
            "account_mfa_recovery_codes": "POST",
            "account_revoke_sessions": "POST",
            "admin_reset_user_mfa": "POST",
            "audit_verify": "POST",
            "notification_read": "POST",
            "notification_dismiss": "POST",
            "notifications_read_all": "POST",
            "account_notification_preferences": "POST",
            "admin_create_announcement": "POST",
            "change_user_manager": "POST",
            "admin_change_password_legacy": "POST",
            "change_password": "POST",
            "set_counts": "POST",
            "update_inventory": "POST",
            "delete_item": "DELETE",
            "bulk_update_inventory": "POST",
            "move_quantity": "POST",
            "add_deck_card": "POST",
            "delete_deck_card": "POST",
            "edit_deck_card": "POST",
            "bulk_update_deck_cards": "POST",
            "update_deck_settings": "POST",
            "update_deck_cover": "POST",
            "assign_free_to_deck": "POST",
            "move_inventory_to_deck": "POST",
            "delete_deck": "POST",
            "decks_import": "POST",
            "import_csv": "POST",
            "api_scanner_mobile_scan": "POST",
            "api_scanner_mobile_recognize": "POST",
            "api_scanner_mobile_match_image": "POST",
            "refresh_prices": "POST",
            "test_discord": "POST",
            "admin_refresh_scryfall_bulk": "POST",
            "enrich_metadata": "POST",
        }
        if request.endpoint in write_methods:
            if request.method == write_methods[request.endpoint]:
                if current_user() and not csrf_valid():
                    return "CSRF validation failed", 400
                return None

        return jsonify({
            "success": False,
            "error": "This application route is not enabled in PostgreSQL mode yet.",
        }), 503

    # Host allow-list. For the public deployment, use the exact Cloudflare hostname.
    if TRUSTED_HOSTS:
        host = str(request.host.split(":", 1)[0]).lower()
        if host not in TRUSTED_HOSTS:
            return "Bad Request", 400

    path = request.path
    if (
        path == "/api/health"
        or path.startswith("/static/")
        or request.endpoint in {"login", "login_post"} | MFA_PRE_AUTH_ENDPOINTS
    ):
        pass
    elif path.startswith("/api/"):
        # Every application API, including scanner catalog sync, requires a
        # signed-in CardScanner account session.
        user = current_user()
        if not user:
            return jsonify({"success": False, "error": "Authentication required"}), 401
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not csrf_valid():
            return jsonify({"success": False, "error": "CSRF validation failed"}), 400
    elif REQUIRE_LOGIN and not current_user():
        return redirect(url_for("login", next=request.full_path if request.query_string else request.path))

    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not path.startswith("/api/") and request.endpoint != "login_post" and request.endpoint not in MFA_PRE_AUTH_ENDPOINTS:
        if current_user() and not csrf_valid():
            return "CSRF validation failed", 400

    # Vendor accounts are deliberately restricted to vending and logout.
    user = current_user()
    if user and str(user["role"]).lower() == "vendor" and not int(user["is_admin"]):
        allowed = {"vending_view", "vending_export_csv", "vending_labels", "index", "preferences_page", "set_collection_visibility", "logout", "login", "login_post", "static",
                   "account_mfa_setup", "account_mfa_enable", "account_mfa_disable", "account_mfa_recovery_codes",
                   "account_revoke_sessions",
                   "notifications_page", "api_notifications", "api_notifications_unread_count",
                   "notification_read", "notification_dismiss", "notifications_read_all",
                   "account_notification_preferences"}
        if request.endpoint not in allowed and not path.startswith("/static/"):
            return render_template("login.html", next_url="", error="This account only has access to the Vending area."), 403


@app.after_request
def security_headers(response):
    # Inventory data is private; don't leave authenticated pages in shared/browser caches.
    if session.get("username"):
        response.headers.setdefault("Cache-Control", "private, no-store")
        response.headers.setdefault("Pragma", "no-cache")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    is_scanner_mobile = request.path == "/scanner/mobile" or request.path.startswith("/scanner/mobile/")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(self), microphone=(), geolocation=()" if is_scanner_mobile
        else "camera=(), microphone=(), geolocation=()"
    )
    response.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
    # The mobile page uses Tesseract.js from jsDelivr. Printing search and prices are
    # served from the local catalog; the page does not call the Scryfall API.
    # Keep these allowances scoped to the scanner page.
    if is_scanner_mobile:
        csp = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob: https://cards.scryfall.io https://*.scryfall.com; "
            "font-src 'self' data:; "
            "connect-src 'self' https://cdn.jsdelivr.net; "
            "worker-src 'self' blob:; "
            "media-src 'self' blob:; "
            "frame-src 'none'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
        )
    else:
        csp = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https://cards.scryfall.io https://*.scryfall.com; "
            "font-src 'self' data:; connect-src 'self'; frame-src 'none'; object-src 'none'; "
            "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
        )
    if getattr(g, "turnstile_widget", False):
        # Only pages that render the widget may load Cloudflare's script and frame.
        csp = (
            csp.replace("script-src 'self'", "script-src 'self' https://challenges.cloudflare.com", 1)
            .replace("connect-src 'self'", "connect-src 'self' https://challenges.cloudflare.com", 1)
            .replace("frame-src 'none'", "frame-src https://challenges.cloudflare.com", 1)
        )
    response.headers.setdefault("Content-Security-Policy", csp)
    if PUBLIC_HTTPS and request.is_secure:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


def migrate_db() -> None:
    conn = connect_inventory()
    # Gunicorn is started with --preload so this startup migration runs once in
    # the master process before workers fork. Avoid changing journal mode from
    # every connection, which can race and fail with "database is locked".
    enable_inventory_wal(conn)
    c = conn.cursor()
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scryfall_id TEXT,
            name TEXT NOT NULL,
            set_code TEXT,
            rarity TEXT,
            price TEXT DEFAULT '0.00',
            scan_time TEXT DEFAULT CURRENT_TIMESTAMP,
            quantity INTEGER DEFAULT 1,
            owner TEXT DEFAULT 'Me',
            finish TEXT DEFAULT 'normal',
            collector_number TEXT,
            tcgplayer_id TEXT
        )
        """
    )
    migrations = (
        ("quantity", "ALTER TABLE inventory ADD COLUMN quantity INTEGER DEFAULT 1"),
        ("owner", "ALTER TABLE inventory ADD COLUMN owner TEXT DEFAULT 'Me'"),
        ("finish", "ALTER TABLE inventory ADD COLUMN finish TEXT DEFAULT 'normal'"),
        ("collector_number", "ALTER TABLE inventory ADD COLUMN collector_number TEXT"),
        ("tcgplayer_id", "ALTER TABLE inventory ADD COLUMN tcgplayer_id TEXT"),
    )
    for _column, ddl in migrations:
        try:
            c.execute(ddl)
        except sqlite3.OperationalError:
            pass

    c.execute("UPDATE inventory SET quantity = 1 WHERE quantity IS NULL OR quantity < 1")
    c.execute("UPDATE inventory SET owner = 'Me' WHERE owner IS NULL OR TRIM(owner) = ''")
    c.execute("UPDATE inventory SET finish = 'normal' WHERE finish IS NULL OR TRIM(finish) = ''")
    c.execute("UPDATE inventory SET finish = lower(finish)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_inventory_name ON inventory(name COLLATE NOCASE)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_inventory_owner ON inventory(owner COLLATE NOCASE)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_inventory_scryfall ON inventory(scryfall_id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_inventory_finish ON inventory(finish)")
    c.execute(
        """CREATE TABLE IF NOT EXISTS price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tcgplayer_id TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            source_updated TEXT NOT NULL,
            normal_price REAL,
            foil_price REAL,
            UNIQUE(tcgplayer_id, source_updated)
        )"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS price_alert_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tcgplayer_id TEXT NOT NULL,
            finish TEXT NOT NULL,
            alerted_at TEXT NOT NULL,
            old_price REAL NOT NULL,
            new_price REAL NOT NULL,
            percent_change REAL NOT NULL,
            owned_quantity INTEGER NOT NULL DEFAULT 0,
            owned_value_gain REAL NOT NULL DEFAULT 0.0
        )"""
    )
    c.execute("CREATE INDEX IF NOT EXISTS idx_price_history_tcg_time ON price_history(tcgplayer_id, captured_at)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_price_alert_tcg_finish_time ON price_alert_log(tcgplayer_id, finish, alerted_at)")
    ensure_card_mapping_table(conn)
    c.execute(
        """CREATE TABLE IF NOT EXISTS card_aliases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scryfall_id TEXT NOT NULL,
            alias TEXT NOT NULL COLLATE NOCASE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(scryfall_id, alias)
        )"""
    )
    c.execute("CREATE INDEX IF NOT EXISTS idx_card_aliases_scryfall ON card_aliases(scryfall_id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_card_aliases_alias ON card_aliases(alias COLLATE NOCASE)")
    try:
        c.execute("ALTER TABLE inventory ADD COLUMN location TEXT DEFAULT 'Free'")
    except sqlite3.OperationalError:
        pass
    try:
        c.execute("ALTER TABLE inventory ADD COLUMN deck_id INTEGER")
    except sqlite3.OperationalError:
        pass
    c.execute("UPDATE inventory SET location='Free' WHERE location IS NULL OR TRIM(location)=''")

    # Vending eligibility is independent from physical storage and deck assignment.
    # Only backfill when this column is first introduced; never re-enable rows that
    # an administrator has intentionally opted out of vending on later restarts.
    existing_columns = {row[1] for row in c.execute("PRAGMA table_info(inventory)").fetchall()}
    if "for_vending" not in existing_columns:
        c.execute("ALTER TABLE inventory ADD COLUMN for_vending INTEGER NOT NULL DEFAULT 0")
        c.execute("UPDATE inventory SET for_vending=1 WHERE LOWER(TRIM(COALESCE(location,'Free')))='free'")
        c.execute("UPDATE inventory SET for_vending=0 WHERE deck_id IS NOT NULL")
    c.execute("UPDATE inventory SET for_vending=0 WHERE for_vending IS NULL")
    c.execute("CREATE INDEX IF NOT EXISTS idx_inventory_location ON inventory(location COLLATE NOCASE)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_inventory_deck_id ON inventory(deck_id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_inventory_for_vending ON inventory(for_vending)")
    c.execute("""CREATE TABLE IF NOT EXISTS card_metadata (
        scryfall_id TEXT PRIMARY KEY, name TEXT, type_line TEXT, colors_json TEXT,
        colors_text TEXT, color_identity_json TEXT, mana_value REAL, mana_cost TEXT,
        oracle_text TEXT, oracle_id TEXT, legalities_json TEXT, updated_at TEXT NOT NULL
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS card_rulings_cache (
        scryfall_id TEXT PRIMARY KEY,
        rulings_json TEXT NOT NULL DEFAULT '[]',
        fetched_at TEXT NOT NULL
    )""")
    for _column, ddl in (
        ("oracle_id", "ALTER TABLE card_metadata ADD COLUMN oracle_id TEXT"),
        ("legalities_json", "ALTER TABLE card_metadata ADD COLUMN legalities_json TEXT"),
    ):
        try:
            c.execute(ddl)
        except sqlite3.OperationalError:
            pass
    c.execute("CREATE INDEX IF NOT EXISTS idx_card_metadata_oracle_id ON card_metadata(oracle_id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_card_metadata_type ON card_metadata(type_line COLLATE NOCASE)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_card_metadata_colors ON card_metadata(colors_text COLLATE NOCASE)")
    c.execute("""CREATE TABLE IF NOT EXISTS decklists (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'manual',
        source_url TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        tags_json TEXT NOT NULL DEFAULT '[]', person_name TEXT,
        cover_filename TEXT, cover_scryfall_id TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS deck_cards (
        id INTEGER PRIMARY KEY AUTOINCREMENT, deck_id INTEGER NOT NULL, name TEXT NOT NULL,
        quantity INTEGER NOT NULL DEFAULT 1, scryfall_id TEXT, set_code TEXT,
        collector_number TEXT, category TEXT, finish TEXT DEFAULT 'normal', tcgplayer_id TEXT,
        role_tags_json TEXT NOT NULL DEFAULT '[]',
        FOREIGN KEY(deck_id) REFERENCES decklists(id) ON DELETE CASCADE
    )""")
    for _column, ddl in (
        ("finish", "ALTER TABLE deck_cards ADD COLUMN finish TEXT DEFAULT 'normal'"),
        ("tcgplayer_id", "ALTER TABLE deck_cards ADD COLUMN tcgplayer_id TEXT"),
        ("role_tags_json", "ALTER TABLE deck_cards ADD COLUMN role_tags_json TEXT NOT NULL DEFAULT '[]'"),
        ("any_printing", "ALTER TABLE deck_cards ADD COLUMN any_printing INTEGER NOT NULL DEFAULT 0"),
        ("proxy_status", "ALTER TABLE deck_cards ADD COLUMN proxy_status TEXT NOT NULL DEFAULT 'none' CHECK (proxy_status IN ('none','wanted','proxied'))"),
    ):
        try:
            c.execute(ddl)
        except sqlite3.OperationalError:
            pass
    for _column, ddl in (
        ("tags_json", "ALTER TABLE decklists ADD COLUMN tags_json TEXT NOT NULL DEFAULT '[]'"),
        ("format", "ALTER TABLE decklists ADD COLUMN format TEXT"),
        ("person_name", "ALTER TABLE decklists ADD COLUMN person_name TEXT"),
        ("cover_filename", "ALTER TABLE decklists ADD COLUMN cover_filename TEXT"),
        ("cover_scryfall_id", "ALTER TABLE decklists ADD COLUMN cover_scryfall_id TEXT"),
    ):
        try:
            c.execute(ddl)
        except sqlite3.OperationalError:
            pass
    c.execute("UPDATE deck_cards SET finish='normal' WHERE finish IS NULL OR TRIM(finish)=''")
    c.execute("CREATE INDEX IF NOT EXISTS idx_decklists_person ON decklists(person_name COLLATE NOCASE)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_deck_cards_deck ON deck_cards(deck_id)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_deck_cards_name ON deck_cards(name COLLATE NOCASE)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_deck_cards_scryfall ON deck_cards(scryfall_id)")
    # One-time compatibility migration for the old schema, where a deck name in
    # `location` implicitly meant membership in that deck. Never repeat this on
    # subsequent starts: storage locations are now independent of deck membership.
    c.execute("CREATE TABLE IF NOT EXISTS app_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    # Basic-land deck entries are generic requirements by default: Archidekt's
    # chosen placeholder art should not constrain which physical Plains/Island/etc.
    # can be assigned. This is a one-time backfill so admins can later opt a row
    # back into exact-art matching in the Edit card dialog.
    basic_land_migration = "deck_basic_lands_any_printing_v1"
    if not c.execute("SELECT 1 FROM app_migrations WHERE name=?", (basic_land_migration,)).fetchone():
        basic_land_names = (
            "plains", "island", "swamp", "mountain", "forest", "wastes",
            "snow-covered plains", "snow-covered island", "snow-covered swamp",
            "snow-covered mountain", "snow-covered forest",
        )
        placeholders = ",".join("?" for _ in basic_land_names)
        c.execute(
            f"UPDATE deck_cards SET any_printing=1 WHERE LOWER(TRIM(name)) IN ({placeholders})",
            basic_land_names,
        )
        c.execute("INSERT OR IGNORE INTO app_migrations(name,applied_at) VALUES(?,?)",
                  (basic_land_migration, datetime.now(timezone.utc).isoformat()))
    migrated = c.execute("SELECT 1 FROM app_migrations WHERE name='deck_location_to_deck_id_v1'").fetchone()
    if not migrated:
        try:
            c.execute(
                """UPDATE inventory SET deck_id=(SELECT d.id FROM decklists d
                       WHERE LOWER(TRIM(d.name))=LOWER(TRIM(inventory.location))
                       ORDER BY d.updated_at DESC LIMIT 1)
                   WHERE deck_id IS NULL AND LOWER(COALESCE(location,'Free')) <> 'free'
                     AND EXISTS (SELECT 1 FROM decklists d WHERE LOWER(TRIM(d.name))=LOWER(TRIM(inventory.location)))"""
            )
        except sqlite3.Error:
            pass
        c.execute("INSERT OR IGNORE INTO app_migrations(name, applied_at) VALUES('deck_location_to_deck_id_v1', ?)", (datetime.now(timezone.utc).isoformat(),))

    ensure_people_and_auth(conn)
    # Decks have exactly one person owner. Normalize them to the existing
    # person record named Jonathan. The previous v39.12 draft accidentally
    # created the display name "People Jonathan"; this follow-up migration
    # corrects deck ownership without changing inventory.owner or card data.
    owner_migration = "deck_single_owner_jonathan_v2"
    if not c.execute("SELECT 1 FROM app_migrations WHERE name=?", (owner_migration,)).fetchone():
        c.execute("INSERT OR IGNORE INTO people(name,active) VALUES('Jonathan',1)")
        c.execute("UPDATE people SET active=1 WHERE name='Jonathan' COLLATE NOCASE")
        c.execute("UPDATE decklists SET person_name='Jonathan'")
        # Retire the erroneous person entry only when no inventory rows refer
        # to it. If such rows exist, preserve that ownership record untouched.
        legacy_alias_used = c.execute(
            "SELECT 1 FROM inventory WHERE LOWER(TRIM(COALESCE(owner,'')))=LOWER(?) LIMIT 1",
            ("People Jonathan",),
        ).fetchone()
        if not legacy_alias_used:
            c.execute("UPDATE people SET active=0 WHERE name='People Jonathan' COLLATE NOCASE")
        c.execute("INSERT OR IGNORE INTO app_migrations(name,applied_at) VALUES(?,?)",
                  (owner_migration, datetime.now(timezone.utc).isoformat()))
    conn.commit()
    conn.close()


def attach_art_join(conn: sqlite3.Connection) -> str:
    """Attach the local printing/tag catalog, creating an empty compatible DB if needed."""
    art_join = (
        "LEFT JOIN (SELECT NULL AS scryfall_id, "
        "NULL AS tcgplayer_id, NULL AS collector_number, "
        "NULL AS oracle_id, NULL AS illustration_id) a ON 1=0"
    )
    try:
        ensure_art_catalog_schema(DB_ART)
        conn.execute("ATTACH DATABASE ? AS art_db", (str(DB_ART),))
        conn.execute("SELECT 1 FROM art_db.card_art LIMIT 1").fetchone()
        art_join = "LEFT JOIN art_db.card_art a ON i.scryfall_id = a.scryfall_id"
    except (OSError, sqlite3.Error) as exc:
        app.logger.warning("Could not attach the local Scryfall catalog: %s", exc)
        try:
            conn.execute("DETACH DATABASE art_db")
        except sqlite3.Error:
            pass
    mapping_join = "LEFT JOIN card_price_mapping m ON m.scryfall_id = i.scryfall_id"
    return f"{art_join}\n{mapping_join}"


def to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_qty(value: Any, default: int = 1) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


_PRICE_CACHE: dict[str, Any] = {"key": None, "prices": {}}
_PRICE_CACHE_LOCK = threading.Lock()


def get_tcg_prices() -> dict[str, dict[str, Any]]:
    """Return parsed TCGplayer prices, re-reading the file only when it changes.

    The snapshot is large; parsing it on every call made each page load slow.
    The cache is keyed on (mtime_ns, size), and the updater writes the file
    atomically, so a changed key means a complete new file.
    """
    try:
        st = PRICES_FILE.stat()
    except OSError:
        return {}
    key = (st.st_mtime_ns, st.st_size)
    with _PRICE_CACHE_LOCK:
        if _PRICE_CACHE["key"] == key:
            return _PRICE_CACHE["prices"]
        prices = _load_tcg_prices_from_disk()
        # Do not cache a failed parse, so the next request retries.
        if prices or st.st_size == 0:
            _PRICE_CACHE["key"] = key
            _PRICE_CACHE["prices"] = prices
        return prices


def _load_tcg_prices_from_disk() -> dict[str, dict[str, Any]]:
    prices: dict[str, dict[str, Any]] = {}
    try:
        data = json.loads(PRICES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        app.logger.warning("Could not load %s: %s", PRICES_FILE, exc)
        return prices

    for item in data.get("results", []):
        pid_raw = item.get("productId")
        if not pid_raw:
            continue
        try:
            pid = str(int(float(pid_raw)))
        except (TypeError, ValueError):
            continue
        entry = prices.setdefault(pid, {
            "normal": None, "foil": None,
            "normal_low": None, "foil_low": None,
        })
        subtype = str(item.get("subTypeName") or "").lower()
        variant = "foil" if ("foil" in subtype or "etched" in subtype) else "normal"

        # Keep the actual TCGCSV lowPrice separate from the normal price used
        # elsewhere in the app (marketPrice, falling back to mid/low).
        low_price = item.get("lowPrice")
        low_key = f"{variant}_low"
        if low_price is not None and entry[low_key] is None:
            entry[low_key] = low_price

        price = item.get("marketPrice")
        if price is None:
            price = item.get("midPrice")
        if price is None:
            price = low_price
        if price is not None and entry[variant] is None:
            entry[variant] = price
    return prices


def get_price_meta() -> dict[str, Any]:
    if not PRICE_META_FILE.exists():
        return {}
    try:
        return json.loads(PRICE_META_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def scryfall_image_url(scryfall_id: str | None) -> str | None:
    if not scryfall_id:
        return None
    sid = str(scryfall_id).strip().lower()
    if len(sid) < 2:
        return None
    return f"https://cards.scryfall.io/normal/front/{sid[0]}/{sid[1]}/{sid}.jpg"


def card_value(item: dict[str, Any], prices: dict[str, dict[str, Any]]) -> tuple[float, float, float]:
    tcg_id = str(item.get("tcgplayer_id")) if item.get("tcgplayer_id") else None
    current = prices.get(tcg_id, {}) if tcg_id else {}
    normal = current.get("normal")
    foil = current.get("foil")
    scanned = to_float(item.get("scanned_price"))
    finish = normalize_finish(item.get("finish"))
    # Use the exact finish price when it exists; etched must not borrow generic foil.
    unit = current.get(finish)
    if unit is None:
        unit = scanned
    unit = to_float(unit, scanned)
    return to_float(normal, 0.0), to_float(foil, 0.0), unit


def deck_price_summary(comparison: list[dict[str, Any]], prices: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Summarize deck prices using the exact printing/finish selected in its decklist.

    Owned value uses the number of copies satisfied by the selected owner's
    assigned + unassigned inventory, priced at the requested deck printing.
    """
    totals = {
        "low_total": 0.0,
        "market_total": 0.0,
        "owned_value": 0.0,
        "missing_cost": 0.0,
    }
    unpriced = {key: 0 for key in totals}
    priced_quantities = {key: 0 for key in totals}
    quantities = {
        "low_total": "required",
        "market_total": "required",
        "owned_value": "owned",
        "missing_cost": "missing",
    }

    for item in comparison:
        tcg_id = str(item.get("tcgplayer_id") or "").strip()
        finish = normalize_finish(item.get("finish"))
        price_row = prices.get(tcg_id, {}) if tcg_id else {}
        market = price_row.get(finish)
        low = price_row.get(f"{finish}_low")
        price_by_metric = {
            "low_total": low,
            "market_total": market,
            "owned_value": market,
            "missing_cost": market,
        }
        for metric, quantity_key in quantities.items():
            quantity = max(0, int(item.get(quantity_key) or 0))
            unit_price = price_by_metric[metric]
            if not quantity:
                continue
            if unit_price is None:
                unpriced[metric] += quantity
            else:
                totals[metric] += to_float(unit_price) * quantity
                priced_quantities[metric] += quantity

    def display(metric: str) -> str:
        # Keep a partial subtotal visible even when its priced cards total $0.00.
        # A dash is reserved for the case where no copy has usable price data.
        return f"${totals[metric]:,.2f}" if priced_quantities[metric] > 0 or not unpriced[metric] else "—"

    def detail(metric: str, label: str) -> str:
        count = unpriced[metric]
        if count == 0:
            return label
        noun = "copy" if count == 1 else "copies"
        if priced_quantities[metric] > 0:
            return f"Partial total; excludes {count:,} {noun} missing price data"
        return f"{count:,} {noun} missing price data"

    return {
        "low_total": display("low_total"),
        "market_total": display("market_total"),
        "owned_value": display("owned_value"),
        "missing_cost": display("missing_cost"),
        "low_detail": detail("low_total", "TCGCSV lowest listed price"),
        "market_detail": detail("market_total", "TCGCSV market price"),
        "owned_detail": detail("owned_value", "Current value of copies counted toward this deck"),
        "missing_detail": detail("missing_cost", "Estimated cost at current prices"),
    }


def parse_scryfall_search(search: str) -> tuple[list[str], list[Any], str | None, str | None]:
    """Parse a useful local subset of Scryfall query syntax into parameterized SQL.

    Supported card queries include free-text names/collector numbers, set:, cn:,
    name:, t:/type:, o:/oracle:, c:, r:/rarity:, is:foil/nonfoil, and common
    collection helpers owner:, loc:/location:, deck:, and vending:true/false.
    order:set/name/collector/usd and direction:asc/desc can also be used.
    Unsupported qualifiers fall back to ordinary text search rather than SQL.
    """
    where: list[str] = []
    args: list[Any] = []
    order_override: str | None = None
    direction_override: str | None = None
    token_pattern = re.compile(
        r'-?[A-Za-z][A-Za-z0-9_]*(?:>=|<=|!=|=|:|>|<)"(?:\\.|[^"\\])*"'
        r'|-?[A-Za-z][A-Za-z0-9_]*(?:>=|<=|!=|=|:|>|<)\S+'
        r'|-(?:"(?:\\.|[^"\\])*"|\S+)'
        r'|"(?:\\.|[^"\\])*"|\S+'
    )
    tokens = token_pattern.findall(search or "")
    rarity_rank = {"common": 1, "uncommon": 2, "rare": 3, "mythic": 4, "mythic rare": 4}

    def append(expr: str, values: list[Any], negated: bool) -> None:
        where.append(f"NOT ({expr})" if negated else f"({expr})")
        args.extend(values)

    for raw in tokens:
        negated = raw.startswith("-")
        token = raw[1:] if negated else raw
        field = None
        operator = None
        value = None
        for op in (">=", "<=", "!=", ":", "=", ">", "<"):
            if op in token:
                possible_field, possible_value = token.split(op, 1)
                if possible_field and possible_value and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", possible_field):
                    field, operator, value = possible_field.lower(), op, possible_value
                    break
        if value is not None:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1].replace('\\"', '"').replace('\\\\', '\\')
            if field == "order":
                order_map = {"set": "set", "name": "name", "collector": "number", "number": "number", "usd": "price", "price": "price", "cmc": "cmc", "date": "date", "released": "date"}
                order_override = order_map.get(value.lower(), order_override)
                continue
            if field in {"direction", "dir"}:
                if value.lower() in {"asc", "desc"}:
                    direction_override = value.lower()
                continue
            if field in {"art", "atag", "arttag", "otag", "oracletag", "oracle_tag", "function"}:
                tag_type = "art" if field in {"art", "atag", "arttag"} else "oracle"
                safe_value = value.replace("%", "").replace("_", "")
                pattern = f"%{safe_value.replace('*', '%')}%"
                if tag_type == "art":
                    expr = """EXISTS (
                        SELECT 1 FROM art_db.art_tag_assignments ata
                        JOIN art_db.scryfall_tags st ON st.id = ata.tag_id AND st.tag_type = 'art'
                        JOIN art_db.card_art_faces af ON af.illustration_id = ata.illustration_id
                        WHERE af.scryfall_id = i.scryfall_id
                          AND (st.slug LIKE ? COLLATE NOCASE OR st.label LIKE ? COLLATE NOCASE
                               OR EXISTS (SELECT 1 FROM art_db.scryfall_tag_aliases sa
                                          WHERE sa.tag_id = st.id AND sa.alias LIKE ? COLLATE NOCASE))
                    )"""
                else:
                    expr = """EXISTS (
                        SELECT 1 FROM art_db.oracle_tag_assignments ota
                        JOIN art_db.scryfall_tags st ON st.id = ota.tag_id AND st.tag_type = 'oracle'
                        WHERE ota.oracle_id = COALESCE(cm.oracle_id, a.oracle_id)
                          AND (st.slug LIKE ? COLLATE NOCASE OR st.label LIKE ? COLLATE NOCASE
                               OR EXISTS (SELECT 1 FROM art_db.scryfall_tag_aliases sa
                                          WHERE sa.tag_id = st.id AND sa.alias LIKE ? COLLATE NOCASE))
                    )"""
                append(expr, [pattern, pattern, pattern], negated or operator == "!=")
                continue
            if field in {"set", "s"}:
                pattern = value.replace("*", "%")
                if "%" in pattern or "_" in pattern:
                    append("COALESCE(i.set_code, '') LIKE ? COLLATE NOCASE", [pattern], negated)
                else:
                    append("COALESCE(i.set_code, '') = ? COLLATE NOCASE", [value.upper()], negated)
                continue
            if field in {"cn", "collector", "collector_number"}:
                col = "COALESCE(CAST(COALESCE(i.collector_number, a.collector_number) AS TEXT), '')"
                pattern = value.replace("*", "%")
                if "%" in pattern or "_" in pattern:
                    append(f"{col} LIKE ? COLLATE NOCASE", [pattern], negated)
                else:
                    append(f"{col} = ? COLLATE NOCASE", [value], negated)
                continue
            if field in {"name", "card"}:
                append("i.name LIKE ? COLLATE NOCASE", [f"%{value}%"], negated)
                continue
            if field in {"t", "type"}:
                parts = [part for part in re.split(r"\s+", value) if part]
                expr = " AND ".join("COALESCE(cm.type_line, '') LIKE ? COLLATE NOCASE" for _ in parts) or "1=1"
                append(expr, [f"%{part}%" for part in parts], negated)
                continue
            if field in {"o", "oracle"}:
                append("COALESCE(cm.oracle_text, '') LIKE ? COLLATE NOCASE", [f"%{value.replace('*', '%')}%" if "*" not in value else f"%{value.replace('*', '%')}"], negated)
                continue
            if field in {"c", "color", "colors"}:
                color_value = value.lower().replace(" ", "")
                if color_value in {"colorless", "c"}:
                    expr, vals = "COALESCE(cm.colors_text, '') = ''", []
                elif color_value in {"multicolor", "multi"}:
                    expr, vals = "length(COALESCE(cm.colors_text, '')) > 1", []
                else:
                    symbols = [ch.upper() for ch in color_value if ch.upper() in "WUBRG"]
                    if not symbols:
                        expr, vals = "1=0", []
                    elif operator in {"=", "!="}:
                        expr, vals = "UPPER(COALESCE(cm.colors_text, '')) = ?", ["".join(ch for ch in "WUBRG" if ch in symbols)]
                    else:
                        expr = " AND ".join("UPPER(COALESCE(cm.colors_text, '')) LIKE ?" for _ in symbols)
                        vals = [f"%{ch}%" for ch in symbols]
                append(expr, vals, negated or operator == "!=")
                continue
            if field in {"r", "rarity"}:
                rank_expr = "CASE LOWER(COALESCE(i.rarity,'')) WHEN 'common' THEN 1 WHEN 'uncommon' THEN 2 WHEN 'rare' THEN 3 WHEN 'mythic' THEN 4 WHEN 'mythic rare' THEN 4 ELSE 0 END"
                rarity = rarity_rank.get(value.lower())
                if operator in {">=", "<=", ">", "<", "=", "!="} and rarity is not None:
                    sql_op = "=" if operator == ":" else operator
                    append(f"{rank_expr} {sql_op} ?", [rarity], negated)
                elif operator in {":", "="}:
                    append("LOWER(COALESCE(i.rarity,'')) = ?", [value.lower()], negated)
                else:
                    append("1=0", [], negated)
                continue
            if field == "is":
                flag = value.lower()
                if flag in {"foil", "etched"}:
                    append("LOWER(COALESCE(i.finish,'normal')) IN ('foil','etched','etched foil','foil etched')", [], negated)
                elif flag in {"nonfoil", "normal"}:
                    append("LOWER(COALESCE(i.finish,'normal')) NOT IN ('foil','etched','etched foil','foil etched')", [], negated)
                else:
                    # Unknown is: qualifiers fall back to text search, rather than falsely matching everything.
                    needle = f"%{token}%"
                    append("(i.name LIKE ? COLLATE NOCASE OR COALESCE(i.collector_number, a.collector_number) LIKE ? COLLATE NOCASE)", [needle, needle], negated)
                continue
            if field == "owner":
                append("COALESCE(i.owner,'Me') = ? COLLATE NOCASE", [value], negated or operator == "!=")
                continue
            if field in {"loc", "location"}:
                append("COALESCE(i.location,'Free') = ? COLLATE NOCASE", [value], negated or operator == "!=")
                continue
            if field == "deck":
                if value.lower() in {"none", "unassigned", "free"}:
                    append("i.deck_id IS NOT NULL", [], not (negated or operator == "!="))
                else:
                    append("i.deck_id = (SELECT d.id FROM decklists d WHERE d.name = ? COLLATE NOCASE ORDER BY d.updated_at DESC LIMIT 1)", [value], negated or operator == "!=")
                continue
            if field == "vending":
                want = value.lower() in {"1", "true", "yes", "on", "available"}
                append("COALESCE(i.for_vending,0) = ?", [1 if want else 0], negated or operator == "!=")
                continue
            # Unknown key:value terms remain searchable as text.
            needle = f"%{token}%"
            append("(i.name LIKE ? COLLATE NOCASE OR COALESCE(i.collector_number, a.collector_number) LIKE ? COLLATE NOCASE OR COALESCE(i.set_code,'') LIKE ? COLLATE NOCASE)", [needle, needle, needle], negated)
            continue

        # Plain words/quoted phrases search card name, collector number, and aliases.
        plain = token.strip('"')
        if not plain:
            continue
        needle = f"%{plain}%"
        append(
            "(i.name LIKE ? COLLATE NOCASE OR COALESCE(i.collector_number, a.collector_number) LIKE ? COLLATE NOCASE OR EXISTS (SELECT 1 FROM card_aliases ca WHERE ca.scryfall_id = i.scryfall_id AND ca.alias LIKE ? COLLATE NOCASE))",
            [needle, needle, needle], negated,
        )
    return where, args, order_override, direction_override


def _inventory_filter_parts(
    search: str, owner_filter: str | list[str], finish_filter: str,
    type_filter: str = "", color_filter: str = "", location_filter: str = "", vending_filter: str = "",
) -> tuple[list[str], list[Any], str | None, str | None]:
    """Build the common safe WHERE clauses for inventory rows and summary queries."""
    where, args, query_order, query_direction = parse_scryfall_search(search)
    if isinstance(owner_filter, (list, tuple, set)):
        scoped_owners = list(dict.fromkeys(str(name) for name in owner_filter if str(name)))
        if scoped_owners:
            placeholders = ", ".join("?" for _ in scoped_owners)
            where.append(f"IFNULL(i.owner, 'Me') IN ({placeholders})")
            args.extend(scoped_owners)
        else:
            where.append("1 = 0")
    elif owner_filter:
        where.append("IFNULL(i.owner, 'Me') = ?")
        args.append(owner_filter)
    if finish_filter:
        where.append("IFNULL(NULLIF(i.finish, ''), 'normal') = ?")
        args.append(finish_filter)
    if type_filter:
        where.append("COALESCE(cm.type_line, '') LIKE ? COLLATE NOCASE")
        args.append(f"%{type_filter}%")
    if color_filter == "multicolor":
        where.append("length(COALESCE(cm.colors_text, '')) > 1")
    elif color_filter == "colorless":
        where.append("COALESCE(cm.colors_text, '') = ''")
    elif color_filter:
        where.append("COALESCE(cm.colors_text, '') LIKE ? COLLATE NOCASE")
        args.append(f"%{color_filter}%")
    if location_filter:
        where.append("COALESCE(i.location, 'Free') = ? COLLATE NOCASE")
        args.append(location_filter)
    if vending_filter == "yes":
        where.append("COALESCE(i.for_vending,0) = 1")
    elif vending_filter == "no":
        where.append("COALESCE(i.for_vending,0) = 0")
    return where, args, query_order, query_direction


def inventory_summary(
    search: str, owner_filter: str | list[str], finish_filter: str, sort_key: str, direction: str,
    type_filter: str = "", color_filter: str = "", location_filter: str = "", vending_filter: str = "",
):
    """Calculate totals using a lightweight query without materializing card metadata/aliases."""
    prices = get_tcg_prices()
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_inventory import fetch_inventory_summary_rows

        conn = connect_app_database()
        try:
            rows = fetch_inventory_summary_rows(
                conn,
                search,
                owner_filter,
                finish_filter,
                sort_key,
                direction,
                type_filter,
                color_filter,
                location_filter,
                vending_filter,
            )
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        join_sql = attach_art_join(conn)
        where, args, _, _ = _inventory_filter_parts(
            search, owner_filter, finish_filter, type_filter, color_filter, location_filter, vending_filter
        )
        where_sql = "WHERE " + " AND ".join(where) if where else ""
        owner_expr = "IFNULL(i.owner, 'Me')"
        finish_expr = "IFNULL(NULLIF(i.finish, ''), 'normal')"
        quantity_expr = "CASE WHEN i.quantity IS NULL OR CAST(i.quantity AS INTEGER) < 1 THEN 1 ELSE CAST(i.quantity AS INTEGER) END"
        tcg_id_expr = "COALESCE(NULLIF(TRIM(i.tcgplayer_id), ''), NULLIF(TRIM(a.tcgplayer_id), ''), NULLIF(TRIM(m.tcgplayer_id), ''))"
        try:
            # Inventory rows are often split by storage location or scan session even
            # when they share the same price identity. Aggregate compatible rows in SQL
            # before computing collection totals, but retain the number of physical rows
            # separately for the pagination count.
            rows = conn.execute(
                f"""SELECT i.scryfall_id, {owner_expr} AS owner, {finish_expr} AS finish,
                           SUM({quantity_expr}) AS quantity, COUNT(*) AS row_count,
                           i.price AS scanned_price, {tcg_id_expr} AS tcgplayer_id
                    FROM inventory i
                    {join_sql}
                    LEFT JOIN card_metadata cm ON cm.scryfall_id = i.scryfall_id
                    {where_sql}
                    GROUP BY i.scryfall_id, {owner_expr}, {finish_expr}, i.price, {tcg_id_expr}""",
                args,
            ).fetchall()
        finally:
            conn.close()

    owner_totals: dict[str, float] = {}
    owner_counts: dict[str, dict[str, int]] = {}
    owner_row_counts: dict[str, int] = {}
    finish_totals = {"normal": 0, "foil": 0}
    grand_total = 0.0
    for row in rows:
        item = dict(row)
        finish = finish_count_bucket(item.get("finish"))
        quantity = parse_qty(item.get("quantity"))
        _, _, unit_value = card_value(item, prices)
        row_value = unit_value * quantity
        owner = str(item.get("owner") or "Me")
        owner_totals[owner] = owner_totals.get(owner, 0.0) + row_value
        owner_counts.setdefault(owner, {"normal": 0, "foil": 0})[finish] += quantity
        owner_row_counts[owner] = owner_row_counts.get(owner, 0) + int(item.get("row_count") or 0)
        finish_totals[finish] += quantity
        grand_total += row_value
    row_count = sum(owner_row_counts.values())
    return owner_totals, owner_counts, grand_total, finish_totals, row_count, owner_row_counts


def _fetch_inventory_price_trends(conn, rows) -> dict[str, list[dict[str, Any]]]:
    """Load at most the two most recent history points for visible inventory products."""
    product_ids: set[str] = set()
    for row in rows:
        raw = str(row["tcgplayer_id"] or "").strip()
        if not raw:
            continue
        try:
            raw = str(int(float(raw)))
        except (TypeError, ValueError, OverflowError):
            pass
        product_ids.add(raw)

    if not product_ids:
        return {}

    ordered_ids = sorted(product_ids)
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_price_history import fetch_latest_price_trends
        return fetch_latest_price_trends(conn, ordered_ids)

    trends: dict[str, list[dict[str, Any]]] = {}
    for start in range(0, len(ordered_ids), 400):
        chunk = ordered_ids[start:start + 400]
        placeholders = ", ".join("?" for _ in chunk)
        try:
            result = conn.execute(
                f"""
                SELECT tcgplayer_id, captured_at, normal_price, foil_price
                FROM (
                    SELECT
                        tcgplayer_id, captured_at, normal_price, foil_price,
                        ROW_NUMBER() OVER (
                            PARTITION BY tcgplayer_id
                            ORDER BY captured_at DESC, id DESC
                        ) AS history_rank
                    FROM price_history
                    WHERE tcgplayer_id IN ({placeholders})
                ) recent
                WHERE history_rank <= 2
                ORDER BY tcgplayer_id, history_rank
                """,
                chunk,
            ).fetchall()
        except Exception as exc:
            app.logger.debug("Could not load inventory price trends: %s", exc)
            return {}

        for row in result:
            product_id = str(row["tcgplayer_id"] or "").strip()
            if product_id:
                trends.setdefault(product_id, []).append({
                    "normal_price": row["normal_price"],
                    "foil_price": row["foil_price"],
                    "captured_at": row["captured_at"],
                })
    return trends


def _calculate_price_trend(
    history: list[dict[str, Any]],
    finish: str,
) -> tuple[str, float | None]:
    """Compare the latest two values for a finish; changes under 1% are flat."""
    normalized = normalize_finish(finish)
    if normalized == "etched":
        return "unknown", None
    key = "foil_price" if normalized == "foil" else "normal_price"
    if len(history) < 2:
        return "unknown", None

    try:
        latest = float(history[0].get(key))
        previous = float(history[1].get(key))
    except (TypeError, ValueError, OverflowError):
        return "unknown", None

    if previous <= 0:
        return "unknown", None

    percent = ((latest - previous) / previous) * 100
    if abs(percent) < 1.0:
        return "flat", percent
    return ("up" if percent > 0 else "down"), percent


def inventory_rows(
    search: str, owner_filter: str | list[str], finish_filter: str, sort_key: str, direction: str,
    type_filter: str = "", color_filter: str = "", location_filter: str = "", vending_filter: str = "",
    limit: int | None = None, offset: int = 0,
):
    prices = get_tcg_prices()
    price_trend_history: dict[str, list[dict[str, Any]]] = {}
    _, _, query_order, query_direction = parse_scryfall_search(search)
    if query_order:
        sort_key = query_order
    if query_direction:
        direction = query_direction
    direction_sql = "ASC" if direction == "asc" else "DESC"

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_inventory import fetch_inventory_page_rows

        conn = connect_app_database()
        try:
            rows, all_count_rows, page_limit_in_sql = fetch_inventory_page_rows(
                conn,
                search,
                owner_filter,
                finish_filter,
                sort_key,
                direction,
                type_filter,
                color_filter,
                location_filter,
                vending_filter,
                limit=limit,
                offset=offset,
            )
            price_trend_history = _fetch_inventory_price_trends(conn, rows)
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        join_sql = attach_art_join(conn)

        where, args, query_order, query_direction = _inventory_filter_parts(
            search, owner_filter, finish_filter, type_filter, color_filter, location_filter, vending_filter
        )
        if query_order:
            sort_key = query_order
        if query_direction:
            direction = query_direction
        where_sql = "WHERE " + " AND ".join(where) if where else ""

        sort_key = sort_key if sort_key in SORTS else "date"
        direction_sql = "ASC" if direction == "asc" else "DESC"
        price_sort = sort_key in {"normal", "foil", "price", "value"}
        price_sort_join = ""
        sql_sort = SORTS[sort_key] if not price_sort else "i.scan_time"
        if limit is not None and price_sort:
            # Current market prices live in a cached JSON snapshot rather than a SQL
            # table. Load that compact map into a temporary table so price/value sorts
            # can also LIMIT in SQL instead of enriching and sorting the entire library.
            conn.execute("CREATE TEMP TABLE inventory_price_sort (tcgplayer_id TEXT PRIMARY KEY, normal_price REAL, foil_price REAL)")
            conn.executemany(
                "INSERT INTO inventory_price_sort(tcgplayer_id, normal_price, foil_price) VALUES(?,?,?)",
                [(str(pid), to_float(values.get("normal")) if values.get("normal") is not None else None,
                  to_float(values.get("foil")) if values.get("foil") is not None else None)
                 for pid, values in prices.items() if str(pid).strip()],
            )
            joined_tcg_id = "COALESCE(NULLIF(TRIM(i.tcgplayer_id), ''), NULLIF(TRIM(a.tcgplayer_id), ''), NULLIF(TRIM(m.tcgplayer_id), ''))"
            price_sort_join = f"LEFT JOIN inventory_price_sort ips ON ips.tcgplayer_id = {joined_tcg_id}"
            finish_expr = "IFNULL(NULLIF(i.finish, ''), 'normal')"
            quantity_expr = "CASE WHEN i.quantity IS NULL OR CAST(i.quantity AS INTEGER) < 1 THEN 1 ELSE CAST(i.quantity AS INTEGER) END"
            unit_price_expr = (
                f"CASE WHEN {finish_expr} = 'foil' "
                "THEN COALESCE(ips.foil_price, CAST(i.price AS REAL), 0) "
                f"WHEN {finish_expr} = 'etched' THEN COALESCE(CAST(i.price AS REAL), 0) "
                "ELSE COALESCE(ips.normal_price, CAST(i.price AS REAL), 0) END"
            )
            if sort_key == "normal":
                sql_sort = "COALESCE(ips.normal_price, 0)"
            elif sort_key == "foil":
                sql_sort = "COALESCE(ips.foil_price, 0)"
            elif sort_key == "price":
                sql_sort = unit_price_expr
            else:  # value = current/fallback unit price multiplied by the stored quantity
                sql_sort = f"({unit_price_expr}) * ({quantity_expr})"
        if sort_key == "set":
            order_sql = (
                f"COALESCE(i.set_code, '') COLLATE NOCASE {direction_sql}, "
                f"CAST(COALESCE(i.collector_number, a.collector_number, '0') AS INTEGER) {direction_sql}, "
                f"COALESCE(CAST(COALESCE(i.collector_number, a.collector_number) AS TEXT), '') COLLATE NOCASE {direction_sql}"
            )
        else:
            order_sql = f"{sql_sort} {direction_sql}"

        page_limit_in_sql = limit is not None
        query = f"""
            SELECT i.id, i.scryfall_id, i.name, i.set_code, i.rarity,
                   i.price AS scanned_price, i.scan_time,
                   IFNULL(i.quantity, 1) AS quantity, IFNULL(i.owner, 'Me') AS owner,
                   IFNULL(NULLIF(i.finish, ''), 'normal') AS finish,
                   COALESCE(i.collector_number, a.collector_number) AS collector_number,
                   COALESCE(
                        NULLIF(TRIM(i.tcgplayer_id), ''),
                        NULLIF(TRIM(a.tcgplayer_id), ''),
                        NULLIF(TRIM(m.tcgplayer_id), '')
                     ) AS tcgplayer_id,
                   COALESCE(i.location, 'Free') AS location,
                   i.deck_id, COALESCE(i.for_vending, 0) AS for_vending,
                   cm.type_line, cm.colors_text, cm.mana_value, cm.oracle_text, cm.oracle_id, cm.legalities_json, cm.updated_at AS metadata_updated_at,
                   COALESCE((SELECT GROUP_CONCAT(ca.alias, ' · ') FROM card_aliases ca WHERE ca.scryfall_id = i.scryfall_id), '') AS alternate_names
            FROM inventory i
            {join_sql}
            {price_sort_join}
            LEFT JOIN card_metadata cm ON cm.scryfall_id = i.scryfall_id
            {where_sql}
            ORDER BY {order_sql}, i.id ASC
        """
        query_args = list(args)
        safe_limit = max(1, int(limit)) if limit is not None else None
        safe_offset = max(0, int(offset))
        if page_limit_in_sql:
            query += " LIMIT ? OFFSET ?"
            query_args.extend([safe_limit, safe_offset])
        rows = conn.execute(query, query_args).fetchall()

        # Count Normal/Foil copies only for the cards on this page. The old page path
        # grouped the entire inventory on every query, even when rendering 50–100 rows.
        page_sids = sorted({str(row["scryfall_id"]).strip() for row in rows if row["scryfall_id"]})
        if page_limit_in_sql:
            page_has_null_sid = any(not row["scryfall_id"] for row in rows)
            count_predicates = []
            count_args: list[Any] = []
            if page_sids:
                marks = ",".join("?" for _ in page_sids)
                count_predicates.append(f"scryfall_id IN ({marks})")
                count_args.extend(page_sids)
            if page_has_null_sid:
                count_predicates.append("scryfall_id IS NULL")
            if count_predicates:
                all_count_rows = conn.execute(
                    f"""SELECT scryfall_id, IFNULL(owner, 'Me') owner,
                               IFNULL(NULLIF(finish, ''), 'normal') finish,
                               SUM(IFNULL(quantity,1)) qty
                        FROM inventory WHERE {' OR '.join(count_predicates)}
                        GROUP BY scryfall_id, owner, finish""",
                    count_args,
                ).fetchall()
            else:
                all_count_rows = []
        else:
            all_count_rows = conn.execute(
                """SELECT scryfall_id, IFNULL(owner, 'Me') owner,
                          IFNULL(NULLIF(finish, ''), 'normal') finish,
                          SUM(IFNULL(quantity,1)) qty
                   FROM inventory GROUP BY scryfall_id, owner, finish"""
            ).fetchall()
        price_trend_history = _fetch_inventory_price_trends(conn, rows)
        conn.close()

    owner_finish: dict[tuple[str, str], dict[str, int]] = {}
    card_finish: dict[str, dict[str, int]] = {}
    for r in all_count_rows:
        sid = r["scryfall_id"] or ""
        owner = r["owner"] or "Me"
        finish = normalize_finish(r["finish"])
        qty = int(r["qty"] or 0)
        owner_finish.setdefault((sid, owner), {"normal": 0, "foil": 0, "etched": 0})[finish] += qty
        card_finish.setdefault(sid, {"normal": 0, "foil": 0, "etched": 0})[finish] += qty

    inventory: list[dict[str, Any]] = []
    owner_totals: dict[str, float] = {}
    owner_counts: dict[str, dict[str, int]] = {}
    grand_total = 0.0
    finish_totals = {"normal": 0, "foil": 0}

    for row in rows:
        item = dict(row)
        item["finish"] = normalize_finish(item.get("finish"))
        item["quantity"] = parse_qty(item.get("quantity"))
        item["for_vending"] = bool(int(item.get("for_vending") or 0))
        normal_price, foil_price, unit_value = card_value(item, prices)
        item["curr_normal"] = normal_price if normal_price else None
        item["curr_foil"] = foil_price if foil_price else None
        item["calculated_unit_price"] = unit_value
        history_key = str(item.get("tcgplayer_id") or "").strip()
        if history_key:
            try:
                history_key = str(int(float(history_key)))
            except (TypeError, ValueError, OverflowError):
                pass
        item["price_trend"], item["price_trend_pct"] = _calculate_price_trend(
            price_trend_history.get(history_key, []),
            item["finish"],
        )
        item["calculated_total_value"] = unit_value * item["quantity"]
        item["image_url"] = scryfall_image_url(item.get("scryfall_id"))
        item["alternate_names"] = str(item.get("alternate_names") or "")
        item["location"] = str(item.get("location") or "Free")
        item["type_line"] = str(item.get("type_line") or "")
        item["colors_text"] = str(item.get("colors_text") or "")
        item["oracle_text"] = str(item.get("oracle_text") or "")
        item["oracle_id"] = str(item.get("oracle_id") or "")
        item["legalities_json"] = str(item.get("legalities_json") or "{}")
        item["metadata_available"] = bool(item["oracle_text"] or item["type_line"] or item["legalities_json"] not in ("", "{}"))

        owner = item["owner"] or "Me"
        owner_totals[owner] = owner_totals.get(owner, 0.0) + item["calculated_total_value"]
        counts = owner_finish.get((item.get("scryfall_id") or "", owner), {"normal": 0, "foil": 0})
        card_counts = card_finish.get(item.get("scryfall_id") or "", {"normal": 0, "foil": 0})
        item["owner_normal_qty"] = counts["normal"]
        item["owner_foil_qty"] = counts["foil"]
        item["card_normal_qty"] = card_counts["normal"]
        item["card_foil_qty"] = card_counts["foil"]
        summary_finish = finish_count_bucket(item["finish"])
        owner_counts.setdefault(owner, {"normal": 0, "foil": 0})
        owner_counts[owner][summary_finish] += item["quantity"]

        finish_totals[summary_finish] += item["quantity"]
        grand_total += item["calculated_total_value"]
        inventory.append(item)

    if sort_key in {"normal", "foil", "price", "value"} and not page_limit_in_sql:
        key_name = {"normal": "curr_normal", "foil": "curr_foil", "price": "calculated_unit_price", "value": "calculated_total_value"}[sort_key]
        inventory.sort(key=lambda x: to_float(x.get(key_name)), reverse=(direction_sql == "DESC"))

    if (
        DATABASE_BACKEND == "postgres"
        and limit is not None
        and sort_key in {"normal", "foil", "price", "value"}
        and not page_limit_in_sql
    ):
        safe_limit = max(1, int(limit))
        safe_offset = max(0, int(offset))
        inventory = inventory[safe_offset:safe_offset + safe_limit]

        owner_totals = {}
        owner_counts = {}
        grand_total = 0.0
        finish_totals = {"normal": 0, "foil": 0}

        for item in inventory:
            owner = str(item.get("owner") or "Me")
            finish = finish_count_bucket(item["finish"])
            quantity = int(item["quantity"] or 0)
            value = float(item["calculated_total_value"] or 0.0)

            owner_totals[owner] = owner_totals.get(owner, 0.0) + value
            owner_counts.setdefault(owner, {"normal": 0, "foil": 0})[finish] += quantity
            finish_totals[finish] += quantity
            grand_total += value

    return inventory, owner_totals, owner_counts, grand_total, finish_totals, len(inventory)


def _scanner_client_data_auth_failure():
    """Require an authorized CardScanner account for desktop catalog downloads."""
    user = current_user()
    if not user:
        return jsonify({"success": False, "error": "Sign in to CardScanner to synchronize desktop scanner data."}), 401
    role = str(user["role"] or "").strip().lower()
    if role == "vendor" and not _scanner_user_is_admin(user):
        return jsonify({"success": False, "error": "Vendor accounts cannot use the card scanner."}), 403
    return None


def _scanner_client_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _prune_scanner_client_postgres_art_snapshots(cache_dir: Path, keep: int = 2) -> None:
    """Bound old revision artifacts while retaining the newest usable snapshots."""
    candidates = sorted(
        cache_dir.glob("mtg_art_hashes-postgres-rev-*.db"),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    for obsolete in candidates[max(1, int(keep)):]:
        try:
            obsolete.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            app.logger.warning("Could not remove obsolete scanner catalog snapshot %s", obsolete.name)


def _scanner_client_postgres_art_snapshot() -> tuple[Path, dict[str, Any]]:
    """Build/cache the legacy MTG SQLite artifact from one PostgreSQL snapshot."""
    global _SCANNER_CLIENT_ART_SNAPSHOT_SIGNATURE
    global _SCANNER_CLIENT_ART_SNAPSHOT_PATH, _SCANNER_CLIENT_ART_SNAPSHOT_INFO

    from postgres.postgres_app_db import connect_app_database
    from postgres.postgres_catalog_export import export_mtg_legacy_art_catalog

    with _SCANNER_CLIENT_ART_SNAPSHOT_LOCK:
        conn = connect_app_database()
        try:
            # All seven legacy tables must reflect the same committed catalog
            # revision, even if a background Scryfall sync runs concurrently.
            conn.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            )
            state = conn.execute(
                """
                SELECT revision, updated_at
                FROM catalog.game_catalog_state
                WHERE game_id = 'mtg'
                """
            ).fetchone()
            if not state:
                raise RuntimeError(
                    "The PostgreSQL MTG catalog state is not initialized."
                )

            revision = int(state["revision"])
            updated_at = state["updated_at"]
            modified_at = (
                updated_at.isoformat()
                if hasattr(updated_at, "isoformat")
                else str(updated_at)
            )
            signature = ("postgres", revision, modified_at)
            cached_path = _SCANNER_CLIENT_ART_SNAPSHOT_PATH
            if (
                signature == _SCANNER_CLIENT_ART_SNAPSHOT_SIGNATURE
                and cached_path is not None
                and cached_path.is_file()
            ):
                return cached_path, dict(_SCANNER_CLIENT_ART_SNAPSHOT_INFO)

            cache_dir = DATA_DIR / ".scanner-client-data"
            cache_dir.mkdir(parents=True, exist_ok=True)
            snapshot_path = cache_dir / (
                f"mtg_art_hashes-postgres-rev-{revision}.db"
            )

            if not snapshot_path.is_file():
                info = export_mtg_legacy_art_catalog(conn, snapshot_path)
                if int(info["catalog_revision"]) != revision:
                    raise RuntimeError(
                        "The PostgreSQL catalog revision changed during export."
                    )
            else:
                snapshot_db = sqlite3.connect(
                    f"{snapshot_path.resolve().as_uri()}?mode=ro",
                    uri=True,
                    timeout=30,
                )
                try:
                    integrity = snapshot_db.execute(
                        "PRAGMA integrity_check"
                    ).fetchone()
                    if not integrity or str(integrity[0]).lower() != "ok":
                        raise RuntimeError(
                            "The cached PostgreSQL art catalog is corrupt."
                        )
                    info = {
                        "catalog_revision": revision,
                        "source_updated_at": modified_at,
                        "card_art": int(
                            snapshot_db.execute(
                                "SELECT COUNT(*) FROM card_art"
                            ).fetchone()[0]
                        ),
                        "phash": int(
                            snapshot_db.execute(
                                """
                                SELECT COUNT(*) FROM card_art
                                WHERE phash IS NOT NULL AND trim(phash) <> ''
                                """
                            ).fetchone()[0]
                        ),
                    }
                finally:
                    snapshot_db.close()

            conn.commit()
        finally:
            conn.close()

        snapshot_info = {
            "row_count": int(info["card_art"]),
            "phash_count": int(info["phash"]),
            "source_modified_at": str(info["source_updated_at"]),
            "catalog_revision": int(info["catalog_revision"]),
        }
        # Touch the selected revision before pruning so frequently requested
        # snapshots remain cached. Keep one previous revision for concurrent
        # client downloads while bounding disk consumption.
        try:
            os.utime(snapshot_path, None)
        except OSError:
            pass
        _prune_scanner_client_postgres_art_snapshots(cache_dir, keep=2)
        _SCANNER_CLIENT_ART_SNAPSHOT_SIGNATURE = signature
        _SCANNER_CLIENT_ART_SNAPSHOT_PATH = snapshot_path
        _SCANNER_CLIENT_ART_SNAPSHOT_INFO = snapshot_info
        return snapshot_path, dict(snapshot_info)


def _scanner_client_art_snapshot() -> tuple[Path, dict[str, Any]]:
    """Build/cache a consistent SQLite backup of the server's art catalog.

    The source database may use WAL mode. sqlite3.Connection.backup() includes
    committed WAL pages and gives the downloader a standalone SQLite file.
    """
    global _SCANNER_CLIENT_ART_SNAPSHOT_SIGNATURE
    global _SCANNER_CLIENT_ART_SNAPSHOT_PATH, _SCANNER_CLIENT_ART_SNAPSHOT_INFO

    if DATABASE_BACKEND == "postgres":
        return _scanner_client_postgres_art_snapshot()

    if not DB_ART.is_file():
        raise FileNotFoundError("The production mtg_art_hashes.db file is unavailable.")

    def source_signature():
        source_stat = DB_ART.stat()
        wal_path = Path(str(DB_ART) + "-wal")
        try:
            wal_stat = wal_path.stat()
            wal_signature = (
                wal_stat.st_dev, wal_stat.st_ino, wal_stat.st_size, wal_stat.st_mtime_ns
            )
            effective_mtime = max(source_stat.st_mtime, wal_stat.st_mtime)
        except FileNotFoundError:
            wal_signature = None
            effective_mtime = source_stat.st_mtime
        signature = (
            source_stat.st_dev,
            source_stat.st_ino,
            source_stat.st_size,
            source_stat.st_mtime_ns,
            wal_signature,
        )
        wal_tag = "none" if wal_signature is None else "-".join(str(value) for value in wal_signature)
        return source_stat, signature, effective_mtime, wal_tag

    with _SCANNER_CLIENT_ART_SNAPSHOT_LOCK:
        for _attempt in range(2):
            source_stat, signature, effective_mtime, wal_tag = source_signature()
            cached_path = _SCANNER_CLIENT_ART_SNAPSHOT_PATH
            if (
                signature == _SCANNER_CLIENT_ART_SNAPSHOT_SIGNATURE
                and cached_path is not None
                and cached_path.is_file()
            ):
                return cached_path, dict(_SCANNER_CLIENT_ART_SNAPSHOT_INFO)

            cache_dir = DATA_DIR / ".scanner-client-data"
            cache_dir.mkdir(parents=True, exist_ok=True)
            snapshot_path = cache_dir / (
                f"mtg_art_hashes-{source_stat.st_ino}-{source_stat.st_mtime_ns}-{source_stat.st_size}-wal-{wal_tag}.db"
            )
            if not snapshot_path.is_file():
                temp_path = cache_dir / f".{uuid4().hex}.sqlite.tmp"
                source_conn = None
                target_conn = None
                try:
                    source_conn = sqlite3.connect(str(DB_ART), timeout=60)
                    source_conn.execute("PRAGMA busy_timeout=10000")
                    target_conn = sqlite3.connect(str(temp_path), timeout=60)
                    source_conn.backup(target_conn, pages=256, sleep=0.05)
                    integrity = target_conn.execute("PRAGMA integrity_check").fetchone()
                    if not integrity or str(integrity[0]).lower() != "ok":
                        raise RuntimeError("The art-hash SQLite snapshot failed integrity_check.")
                    columns = {
                        str(row[1])
                        for row in target_conn.execute("PRAGMA table_info(card_art)").fetchall()
                    }
                    required = {
                        "scryfall_id", "name", "set_code", "rarity",
                        "tcgplayer_id", "phash", "collector_number",
                    }
                    if not required.issubset(columns):
                        missing = ", ".join(sorted(required - columns))
                        raise RuntimeError(f"The art-hash catalog is missing required columns: {missing}")
                    row_count = int(target_conn.execute("SELECT COUNT(*) FROM card_art").fetchone()[0])
                    phash_count = int(target_conn.execute(
                        "SELECT COUNT(*) FROM card_art WHERE COALESCE(TRIM(phash),'') <> ''"
                    ).fetchone()[0])
                    target_conn.commit()
                finally:
                    if target_conn is not None:
                        target_conn.close()
                    if source_conn is not None:
                        source_conn.close()

                _current_stat, current_signature, _current_mtime, _current_wal_tag = source_signature()
                if current_signature != signature:
                    try:
                        temp_path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                os.replace(temp_path, snapshot_path)
            else:
                snapshot_conn = sqlite3.connect(str(snapshot_path), timeout=30)
                try:
                    integrity = snapshot_conn.execute("PRAGMA integrity_check").fetchone()
                    if not integrity or str(integrity[0]).lower() != "ok":
                        raise RuntimeError("The cached art-hash SQLite snapshot is corrupt.")
                    row_count = int(snapshot_conn.execute("SELECT COUNT(*) FROM card_art").fetchone()[0])
                    phash_count = int(snapshot_conn.execute(
                        "SELECT COUNT(*) FROM card_art WHERE COALESCE(TRIM(phash),'') <> ''"
                    ).fetchone()[0])
                finally:
                    snapshot_conn.close()

            info = {
                "row_count": row_count,
                "phash_count": phash_count,
                "source_modified_at": datetime.fromtimestamp(
                    effective_mtime, tz=timezone.utc
                ).isoformat(),
            }
            _SCANNER_CLIENT_ART_SNAPSHOT_SIGNATURE = signature
            _SCANNER_CLIENT_ART_SNAPSHOT_PATH = snapshot_path
            _SCANNER_CLIENT_ART_SNAPSHOT_INFO = info
            return snapshot_path, dict(info)

    raise RuntimeError("The art-hash database changed repeatedly while a download snapshot was being prepared.")


def _scanner_client_data_entry(path: Path, *, source_modified_at: str | None = None) -> dict[str, Any]:
    stat = path.stat()
    return {
        "available": True,
        "size": int(stat.st_size),
        "sha256": _scanner_client_file_sha256(path),
        "modified_at": source_modified_at or datetime.fromtimestamp(
            stat.st_mtime, tz=timezone.utc
        ).isoformat(),
    }


def _scanner_client_data_manifest() -> dict[str, Any]:
    files: dict[str, dict[str, Any]] = {}
    try:
        art_snapshot, art_info = _scanner_client_art_snapshot()
        art_entry = _scanner_client_data_entry(
            art_snapshot, source_modified_at=art_info["source_modified_at"]
        )
        art_entry.update(art_info)
        files["mtg_art_hashes.db"] = art_entry
    except FileNotFoundError:
        app.logger.warning("The art-hash database is unavailable", exc_info=True)
        files["mtg_art_hashes.db"] = {"available": False, "reason": "The art-hash database is unavailable."}
    except Exception:
        app.logger.exception("Could not prepare desktop art-hash download")
        files["mtg_art_hashes.db"] = {"available": False, "reason": "Could not prepare the art-hash database."}

    if PRICES_FILE.is_file():
        try:
            price_entry = _scanner_client_data_entry(PRICES_FILE)
            price_entry["source_updated"] = str(get_price_meta().get("source_updated") or "")
            files["tcg_prices.json"] = price_entry
        except OSError:
            app.logger.exception("Could not read the scanner price file")
            files["tcg_prices.json"] = {"available": False, "reason": "Could not read the price file."}
    else:
        files["tcg_prices.json"] = {
            "available": False,
            "reason": "The production TCGCSV price snapshot has not been created yet.",
        }

    return {
        "success": True,
        "server_time": datetime.now(timezone.utc).isoformat(),
        "price_source_updated": str(get_price_meta().get("source_updated") or ""),
        "files": files,
    }


def insert_or_increment_scan(payload: dict[str, Any]) -> dict[str, Any]:
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_scanner import insert_or_increment_scan as save_postgres_scan

        conn = connect_app_database()
        try:
            result = save_postgres_scan(
                conn,
                payload,
                parse_quantity=parse_qty,
                normalize_finish=normalize_finish,
            )
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    scryfall_id = str(payload.get("scryfall_id") or "").strip()
    name = str(payload.get("name") or "").strip()
    if not scryfall_id or not name:
        raise UserInputError("scryfall_id and name are required")

    submitted_owner = str(payload.get("owner") or "").strip()[:100]
    owner = submitted_owner or "Me"
    finish = normalize_finish(payload.get("finish"))

    # The client may provide person/account IDs for mapping, but these are never
    # treated as authorization claims. Resolve the active person and linked account
    # from the database; owner remains the existing canonical inventory key.
    raw_person_id = payload.get("person_id")
    person_id = None
    expected_account_id = None
    owner_conn = connect_inventory()
    ensure_people_and_auth(owner_conn)
    try:
        if raw_person_id not in (None, ""):
            try:
                person_id = int(raw_person_id)
            except (TypeError, ValueError):
                raise UserInputError("person_id must identify an active server person")
            person = owner_conn.execute(
                """SELECT p.id, p.name, u.username AS account_id
                   FROM people p
                   LEFT JOIN users u ON u.active=1 AND (
                     u.person_id=p.id
                   )
                   WHERE p.id=? AND p.active=1""",
                (person_id,),
            ).fetchone()
            if not person:
                raise UserInputError("Selected person is not active on the server")
            canonical_owner = str(person["name"])
            if submitted_owner and submitted_owner.casefold() != canonical_owner.casefold():
                raise UserInputError("Selected person ID and owner name do not match")
            owner = canonical_owner
            expected_account_id = str(person["account_id"] or "")
            supplied_account_id = str(payload.get("account_id") or "").strip()
            if supplied_account_id != expected_account_id:
                raise UserInputError("The selected person/account mapping is out of date. Refresh scanner options and try again.")
        valid_owner = owner_conn.execute(
            "SELECT id FROM people WHERE name = ? AND active=1 COLLATE NOCASE", (owner,)
        ).fetchone()
    finally:
        owner_conn.close()
    if not valid_owner:
        raise UserInputError(f"Owner '{owner}' is not an active person on the server")

    qty = parse_qty(payload.get("quantity"))
    price = str(payload.get("price") if payload.get("price") is not None else "0.00")
    set_code = str(payload.get("set_code") or "").upper()
    rarity = str(payload.get("rarity") or "Common")
    collector_number = str(payload.get("collector_number") or "").strip() or None
    tcgplayer_id = str(payload.get("tcgplayer_id") or "").strip() or None
    location_raw = payload.get("location")
    if location_raw in (None, ""):
        location_raw = payload.get("storage_location")
    location = str(location_raw or "Free").strip()[:120] or "Free"
    raw_location_id = payload.get("location_id")
    if raw_location_id not in (None, "") and str(raw_location_id).strip().casefold() != location.casefold():
        raise UserInputError("Selected storage location ID and name do not match. Refresh scanner options and try again.")

    raw_vending = payload.get("is_vending", payload.get("vending", payload.get("for_vending", False)))
    if isinstance(raw_vending, bool):
        is_vending = raw_vending
    elif raw_vending in (0, 1):
        is_vending = bool(raw_vending)
    elif str(raw_vending).strip().lower() in {"true", "yes", "on", "1"}:
        is_vending = True
    elif str(raw_vending).strip().lower() in {"false", "no", "off", "0", "", "none"}:
        is_vending = False
    else:
        raise UserInputError("is_vending must be true or false")

    scan_time = str(payload.get("scan_time") or datetime.now(timezone.utc).isoformat())
    # Optional client-generated id. If a scan was saved but the response was lost,
    # the scanner's retry carries the same id and is acknowledged without
    # incrementing the quantity a second time.
    scan_id = str(payload.get("scan_id") or "").strip()[:64] or None

    conn = connect_inventory()
    if scan_id:
        conn.execute("CREATE TABLE IF NOT EXISTS scan_log (scan_id TEXT PRIMARY KEY, row_id INTEGER, quantity INTEGER, created_at TEXT NOT NULL)")
    if not tcgplayer_id and scryfall_id:
        # Mapping resolution may commit its cache write, so complete it before the
        # inventory transaction. The idempotency check itself must be serialized
        # with the row write to prevent simultaneous retries incrementing twice.
        mapping = resolve_scryfall_mapping(scryfall_id, conn)
        tcgplayer_id = mapping.get("tcgplayer_id")
    try:
        conn.execute("BEGIN IMMEDIATE")
        if scan_id:
            seen = conn.execute("SELECT row_id, quantity FROM scan_log WHERE scan_id=?", (scan_id,)).fetchone()
            if seen:
                conn.rollback()
                return {"success": True, "id": seen["row_id"], "quantity": seen["quantity"], "owner": owner,
                        "finish": finish, "name": name, "duplicate": True}
        existing = conn.execute(
            """
            SELECT id, quantity FROM inventory
            WHERE scryfall_id = ? AND owner = ? AND IFNULL(NULLIF(finish,''),'normal') = ?
              AND COALESCE(location,'Free') = ? AND deck_id IS NULL
              AND COALESCE(for_vending,0) = ?
            ORDER BY id LIMIT 1
            """,
            (scryfall_id, owner, finish, location, int(is_vending)),
        ).fetchone()
        if existing:
            new_qty = int(existing["quantity"] or 0) + qty
            conn.execute(
                """
                UPDATE inventory
                SET quantity = ?, scan_time = ?, price = ?,
                    collector_number = COALESCE(?, collector_number),
                    tcgplayer_id = COALESCE(?, tcgplayer_id)
                WHERE id = ?
                """,
                (new_qty, scan_time, price, collector_number, tcgplayer_id, existing["id"]),
            )
            row_id = existing["id"]
        else:
            cur = conn.execute(
                """
                INSERT INTO inventory
                    (scryfall_id, name, set_code, rarity, price, owner, quantity, scan_time, finish, collector_number, tcgplayer_id, location, for_vending)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (scryfall_id, name, set_code, rarity, price, owner, qty, scan_time, finish, collector_number, tcgplayer_id, location, int(is_vending)),
            )
            row_id = cur.lastrowid
            new_qty = qty
        if scan_id:
            conn.execute("INSERT OR IGNORE INTO scan_log(scan_id,row_id,quantity,created_at) VALUES(?,?,?,?)",
                         (scan_id, row_id, new_qty, datetime.now(timezone.utc).isoformat()))
            conn.execute("DELETE FROM scan_log WHERE created_at < ?", ((datetime.now(timezone.utc) - timedelta(days=30)).isoformat(),))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return {
        "success": True,
        "id": row_id,
        "quantity": new_qty,
        "owner": owner,
        "finish": finish,
        "name": name,
        "location": location,
        "is_vending": is_vending,
    }


@app.get("/login")
def login():
    user = current_user()
    if user:
        role = str(user["role"] or "").lower()
        if is_admin_user(user) or role in {"user", "member"}:
            return redirect(url_for("index"))
        return redirect(url_for("vending_view"))
    return render_template("login.html", next_url=safe_next_url(request.args.get("next", "")), error=request.args.get("error", ""))


@app.post("/login")
def login_post():
    username = str(request.form.get("username") or "").strip()[:150]
    password = str(request.form.get("password") or "")
    next_url = safe_next_url(request.form.get("next", ""))
    if not csrf_valid():
        flash("Your login page expired. Please try again.", "error")
        return redirect(url_for("login", next=next_url))
    allowed, rate_msg = check_login_rate_limits(username)
    if not allowed:
        audit_event("login_throttled", "denied", target=_audit_target_for(username))
        flash("Too many failed login attempts. Please wait and try again.", "error")
        return redirect(url_for("login", next=next_url))

    captcha = turnstile.verify(
        TURNSTILE_CONFIG, request.form.get(turnstile.FORM_FIELD), action="login", remote_ip=client_ip()
    )
    if not captcha.ok:
        # Not counted as a failed login: that would let anyone lock a user out.
        audit_event("login_captcha_failed", "denied", target=_audit_target_for(username),
                    details={"reason": captcha.reason})
        flash("Verification failed. Please complete the check and try again.", "error")
        return redirect(url_for("login", next=next_url))

    user = _load_login_user(username)
    if (
        not user
        or not int(user["active"])
        or not check_password_hash(user["password_hash"], password)
    ):
        reason = "unknown account" if not user else ("account inactive" if not int(user["active"]) else "wrong password")
        audit_event("login_failure", "failure",
                    target=str(user["username"]) if user else audit.fingerprint(_audit_key(), username),
                    details={"reason": reason})
        record_failed_login(username)
        flash("Invalid username or password.", "error")
        return redirect(url_for("login", next=next_url))

    # A correct password is only the first step for accounts with two-step
    # login. Failures are not cleared here, so guessing codes after a correct
    # password still runs into the same lockout.
    if _mfa_flag(user):
        _mfa_begin(user["username"], "verify", next_url)
        return redirect(url_for("login_mfa"))
    if mfa_required_for(user):
        _mfa_begin(user["username"], "setup", next_url)
        return redirect(url_for("login_mfa_setup"))

    clear_login_failures(username)
    return redirect(_start_session(user["username"], next_url))


# ------------------------------------------------------------------ two-step login
MFA_PRE_AUTH_ENDPOINTS = frozenset({
    "login_mfa", "login_mfa_post", "login_mfa_setup", "login_mfa_setup_post",
})


def _mfa_material() -> str:
    material = os.environ.get("MFA_ENCRYPTION_KEY", "").strip() or SESSION_SECRET
    if not material:
        raise RuntimeError("Set SESSION_SECRET (or MFA_ENCRYPTION_KEY) to use two-step login.")
    return material


MFA_RECOVERY_VERSION_LEGACY = 1
MFA_RECOVERY_VERSION_CURRENT = 2


def _mfa_flag(row) -> bool:
    try:
        return bool(row["mfa_enabled"])
    except (KeyError, IndexError, TypeError):
        return False


def mfa_required_for(user) -> bool:
    if MFA_REQUIRED_MODE == "all":
        return True
    if MFA_REQUIRED_MODE == "admins":
        return is_admin_user(user)
    return False


def _load_login_user(username: str):
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_auth import get_login_user

        return get_login_user(username)
    conn = connect_inventory()
    try:
        ensure_people_and_auth(conn)
        return conn.execute(
            """
            SELECT username, password_hash, is_admin, role,
                   is_superadmin, active, mfa_enabled, session_version
            FROM users
            WHERE username = ?
            """,
            (username,),
        ).fetchone()
    finally:
        conn.close()


def _start_session(username: str, next_url: str, method: str = "password") -> str:
    """Sign the account in (the single place a login session is created).

    Returns the URL to send the browser to.
    """
    user = _load_login_user(username)
    if not user or not int(user["active"]):
        session.clear()
        return url_for("login")
    # Recorded before the session exists: if the audit log is down, nobody is
    # signed in without a record (unless AUDIT_FAILURE_MODE=open).
    if not audit_event("login_success", actor=user["username"], target=user["username"], details={"method": method}) \
            and AUDIT_FAILURE_MODE == "closed":
        session.clear()
        flash("Sign-in is temporarily unavailable. Please try again shortly or contact an administrator.", "error")
        return url_for("login")
    now = datetime.now(timezone.utc)
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_auth import update_last_login

        update_last_login(user["username"], now)
    else:
        conn = connect_inventory()
        try:
            conn.execute(
                "UPDATE users SET last_login_at=? WHERE username=?",
                (now.isoformat(), user["username"]),
            )
            conn.commit()
        finally:
            conn.close()
    session.clear()
    session.permanent = True
    session["username"] = user["username"]
    session["is_admin"] = bool(int(user["is_admin"]) or int(user["is_superadmin"]) or str(user["role"]).lower() in {"admin", "superadmin"})
    session["is_superadmin"] = bool(int(user["is_superadmin"]) or str(user["role"]).lower() == "superadmin")
    session["csrf_token"] = token_urlsafe(32)
    # The only place the absolute lifetime clock starts.
    session["sv"] = _row_int(user, "session_version", 1)
    session["auth_at"] = int(_session_now())
    session["last_seen"] = int(_session_now())
    role = str(user["role"] or "").lower()
    if is_admin_user(user):
        return next_url if next_url else url_for("index")
    if role in {"user", "member"}:
        allowed_member_next = next_url == url_for("index") or next_url == "/scanner/mobile" or next_url.startswith("/scanner/mobile/")
        return next_url if next_url and allowed_member_next else url_for("index")
    allowed_vendor_next = next_url.startswith("/vending")
    return next_url if next_url and allowed_vendor_next else url_for("vending_view")


def _mfa_begin(username: str, stage: str, next_url: str) -> None:
    """Remember that the password was right but the second step is still due."""
    session.clear()
    session["mfa_pending"] = {
        "u": username, "stage": stage, "next": next_url, "t": int(time.time()),
    }
    session["csrf_token"] = token_urlsafe(32)


def _mfa_pending(stage: str) -> dict | None:
    pending = session.get("mfa_pending")
    if (
        not isinstance(pending, dict)
        or pending.get("stage") != stage
        or not pending.get("u")
        or time.time() - int(pending.get("t") or 0) > MFA_PENDING_SECONDS
    ):
        return None
    return pending


def mfa_load(username: str) -> dict | None:
    conn = _account_connection()
    try:
        row = conn.execute(
            f"SELECT username, mfa_enabled, mfa_secret, mfa_recovery, mfa_recovery_version, mfa_last_counter "
            f"FROM {_account_table('users')} WHERE lower(username)=lower(?)",
            (username,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    try:
        recovery = json.loads(row["mfa_recovery"] or "[]")
    except ValueError:
        recovery = []
    secret = mfa.decrypt_secret(row["mfa_secret"], _mfa_material()) if row["mfa_secret"] else None
    return {
        "username": row["username"],
        "enabled": bool(row["mfa_enabled"]) and secret is not None,
        "secret": secret,
        "recovery": recovery if isinstance(recovery, list) else [],
        "recovery_raw": row["mfa_recovery"] or "",
        "recovery_version": int(row["mfa_recovery_version"] or 1),
        "last_counter": int(row["mfa_last_counter"] or 0),
    }


def _mfa_update(sql: str, params: tuple) -> int:
    conn = _account_connection()
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return int(cur.rowcount or 0)
    finally:
        conn.close()


def migrate_legacy_mfa_data(conn=None, users_table: str | None = None) -> dict[str, int]:
    """Upgrade decryptable v1 TOTP ciphertexts and retire empty legacy recovery sets.

    Recovery-code hashes cannot be re-keyed without the original one-time codes.
    Non-empty v1 sets are therefore marked for user-initiated replacement; new
    enrollments and replacements are stored as version 2.
    """
    owns_connection = conn is None
    table = users_table or _account_table("users")
    prefix = mfa._SECRET_TOKEN_V2_PREFIX
    stats = {
        "secrets_migrated": 0,
        "secrets_unresolved": 0,
        "empty_recovery_sets_upgraded": 0,
        "concurrent_skips": 0,
        "secrets_legacy_remaining": 0,
        "recovery_sets_legacy_remaining": 0,
    }
    material = None
    if owns_connection:
        conn = _account_connection()
    try:
        rows = conn.execute(
            f"SELECT username, mfa_secret, mfa_recovery, mfa_recovery_version "
            f"FROM {table} "
            "WHERE (mfa_secret IS NOT NULL AND mfa_secret NOT LIKE ?) "
            "OR COALESCE(mfa_recovery_version, ?) < ?",
            (prefix + "%", MFA_RECOVERY_VERSION_LEGACY, MFA_RECOVERY_VERSION_CURRENT),
        ).fetchall()
        for row in rows:
            old_secret = row["mfa_secret"]
            new_secret = old_secret
            secret_changed = False
            if old_secret and not str(old_secret).startswith(prefix):
                if material is None:
                    material = _mfa_material()
                plaintext = mfa.decrypt_secret(old_secret, material)
                if plaintext is None:
                    stats["secrets_unresolved"] += 1
                else:
                    candidate = mfa.encrypt_secret(plaintext, material)
                    recovered = mfa.decrypt_secret(candidate, material)
                    if recovered is not None and hmac.compare_digest(recovered, plaintext):
                        new_secret = candidate
                        secret_changed = True
                    else:
                        stats["secrets_unresolved"] += 1

            old_version = int(row["mfa_recovery_version"] or MFA_RECOVERY_VERSION_LEGACY)
            new_version = old_version
            if old_version < MFA_RECOVERY_VERSION_CURRENT:
                try:
                    stored_codes = json.loads(row["mfa_recovery"] or "[]")
                except (TypeError, ValueError):
                    stored_codes = None
                if isinstance(stored_codes, list) and not stored_codes:
                    new_version = MFA_RECOVERY_VERSION_CURRENT

            if new_secret != old_secret or new_version != old_version:
                cur = conn.execute(
                    f"UPDATE {table} SET mfa_secret=?, mfa_recovery_version=? "
                    "WHERE username=? "
                    "AND COALESCE(mfa_secret, '')=COALESCE(?, '') "
                    "AND COALESCE(mfa_recovery_version, ?)=?",
                    (new_secret, new_version, row["username"], old_secret,
                     MFA_RECOVERY_VERSION_LEGACY, old_version),
                )
                if int(cur.rowcount or 0) == 1:
                    if secret_changed:
                        stats["secrets_migrated"] += 1
                    if new_version != old_version:
                        stats["empty_recovery_sets_upgraded"] += 1
                else:
                    stats["concurrent_skips"] += 1

        conn.commit()
        secret_rows = conn.execute(
            f"SELECT COUNT(*) AS total FROM {table} "
            "WHERE mfa_secret IS NOT NULL AND mfa_secret NOT LIKE ?",
            (prefix + "%",),
        ).fetchone()
        recovery_rows = conn.execute(
            f"SELECT COUNT(*) AS total FROM {table} "
            "WHERE COALESCE(mfa_recovery_version, ?) < ?",
            (MFA_RECOVERY_VERSION_LEGACY, MFA_RECOVERY_VERSION_CURRENT),
        ).fetchone()
        stats["secrets_legacy_remaining"] = int(secret_rows["total"] or 0)
        stats["recovery_sets_legacy_remaining"] = int(recovery_rows["total"] or 0)
    except Exception:
        conn.rollback()
        raise
    finally:
        if owns_connection:
            conn.close()

    return stats


def mfa_enable(username: str, secret: str, codes: list[str], counter: int) -> None:
    key = mfa.recovery_key(_mfa_material())
    hashes = json.dumps([mfa.hash_recovery_code(c, key) for c in codes])
    _mfa_update(
        f"UPDATE {_account_table('users')} SET mfa_enabled=?, mfa_secret=?, mfa_recovery=?, "
        "mfa_recovery_version=?, "
        f"mfa_last_counter=?, mfa_enabled_at=?, session_version=session_version+1 "
        f"WHERE lower(username)=lower(?)",
        (True, mfa.encrypt_secret(secret, _mfa_material()), hashes,
         MFA_RECOVERY_VERSION_CURRENT, int(counter),
         datetime.now(timezone.utc).isoformat(), username),
    )


def mfa_disable(username: str) -> None:
    _mfa_update(
        f"UPDATE {_account_table('users')} SET mfa_enabled=?, mfa_secret=NULL, mfa_recovery=NULL, "
        f"mfa_last_counter=0, mfa_enabled_at=NULL, session_version=session_version+1 "
        f"WHERE lower(username)=lower(?)",
        (False, username),
    )


def mfa_replace_recovery(username: str, codes: list[str]) -> None:
    key = mfa.recovery_key(_mfa_material())
    _mfa_update(
        f"UPDATE {_account_table('users')} SET mfa_recovery=?, mfa_recovery_version=?, "
        f"session_version=session_version+1 WHERE lower(username)=lower(?)",
        (json.dumps([mfa.hash_recovery_code(c, key) for c in codes]),
         MFA_RECOVERY_VERSION_CURRENT, username),
    )


def mfa_check_code(state: dict, code: str) -> bool:
    """Check a 6-digit code or a recovery code, and spend it so it works only once."""
    username = state["username"]
    if mfa.looks_like_recovery_code(code):
        material = _mfa_material()
        keys = (
            mfa.recovery_keys(material)
            if int(state.get("recovery_version", MFA_RECOVERY_VERSION_LEGACY)) < MFA_RECOVERY_VERSION_CURRENT
            else mfa.recovery_key(material)
        )
        remaining = mfa.use_recovery_code(code, state["recovery"], keys)
        if remaining is None:
            return False
        # Compare-and-swap so two requests cannot spend the same code twice.
        spent = _mfa_update(
            f"UPDATE {_account_table('users')} SET mfa_recovery=? "
            f"WHERE lower(username)=lower(?) AND mfa_recovery=?",
            (json.dumps(remaining), username, state["recovery_raw"]),
        ) == 1
        if spent:
            audit_event("mfa_recovery_code_used", actor=username, target=username)
        return spent
    counter = mfa.verify_totp(state["secret"], code, state["last_counter"])
    if counter is None:
        return False
    return _mfa_update(
        f"UPDATE {_account_table('users')} SET mfa_last_counter=? "
        f"WHERE lower(username)=lower(?) AND mfa_last_counter<?",
        (counter, username, counter),
    ) == 1


def _mfa_setup_view(*, action: str, pre_auth: bool, username: str, error: str = ""):
    """Show (or re-show) the QR code for the secret being set up in this session."""
    secret = None
    token = session.get("mfa_setup_secret")
    if token:
        secret = mfa.decrypt_secret(token, _mfa_material())
    if not secret:
        secret = mfa.new_secret()
        session["mfa_setup_secret"] = mfa.encrypt_secret(secret, _mfa_material())
    uri = mfa.provisioning_uri(secret, username, MFA_ISSUER)
    return render_template(
        "mfa_setup.html",
        action=action,
        pre_auth=pre_auth,
        qr_svg=mfa.qr_svg(uri),
        secret_text=" ".join(secret[i:i + 4] for i in range(0, len(secret), 4)),
        error=error,
        required=pre_auth or mfa_required_for(current_user()),
    )


def _mfa_confirm_setup(username: str, code: str):
    """Validate the first code of a new enrollment; return the recovery codes or None."""
    token = session.get("mfa_setup_secret")
    secret = mfa.decrypt_secret(token, _mfa_material()) if token else None
    counter = mfa.verify_totp(secret, code) if secret else None
    if counter is None:
        return None
    codes = mfa.new_recovery_codes()
    mfa_enable(username, secret, codes, counter)
    session.pop("mfa_setup_secret", None)
    return codes


@app.get("/login/mfa")
def login_mfa():
    if not _mfa_pending("verify"):
        flash("Your sign-in expired. Please sign in again.", "error")
        return redirect(url_for("login"))
    return render_template("login_mfa.html")


@app.post("/login/mfa")
def login_mfa_post():
    pending = _mfa_pending("verify")
    if not pending:
        flash("Your sign-in expired. Please sign in again.", "error")
        return redirect(url_for("login"))
    if not csrf_valid():
        flash("This page expired. Please try again.", "error")
        return redirect(url_for("login_mfa"))
    username = str(pending["u"])
    allowed, _ = check_login_rate_limits(username)
    if not allowed:
        audit_event("login_throttled", "denied", target=username)
        session.clear()
        flash("Too many failed login attempts. Please wait and try again.", "error")
        return redirect(url_for("login"))
    state = mfa_load(username)
    code = str(request.form.get("code") or "")[:40]
    if not state or not state["enabled"] or not mfa_check_code(state, code):
        audit_event("login_failure", "failure", target=username, details={"reason": "wrong authenticator code"})
        record_failed_login(username)
        flash("That code was not valid. Check the code in your authenticator app and try again.", "error")
        return redirect(url_for("login_mfa"))
    clear_login_failures(username)
    return redirect(_start_session(username, str(pending.get("next") or ""), "password+authenticator"))


@app.get("/login/mfa/setup")
def login_mfa_setup():
    pending = _mfa_pending("setup")
    if not pending:
        flash("Your sign-in expired. Please sign in again.", "error")
        return redirect(url_for("login"))
    return _mfa_setup_view(action=url_for("login_mfa_setup_post"), pre_auth=True, username=str(pending["u"]))


@app.post("/login/mfa/setup")
@audited("mfa_enable_signin")
def login_mfa_setup_post():
    pending = _mfa_pending("setup")
    if not pending:
        flash("Your sign-in expired. Please sign in again.", "error")
        return redirect(url_for("login"))
    if not csrf_valid():
        flash("This page expired. Please try again.", "error")
        return redirect(url_for("login_mfa_setup"))
    username = str(pending["u"])
    allowed, _ = check_login_rate_limits(username)
    if not allowed:
        session.clear()
        flash("Too many failed login attempts. Please wait and try again.", "error")
        return redirect(url_for("login"))
    codes = _mfa_confirm_setup(username, str(request.form.get("code") or ""))
    if codes is None:
        record_failed_login(username)
        return _mfa_setup_view(
            action=url_for("login_mfa_setup_post"), pre_auth=True, username=username,
            error="That code was not valid. Make sure the account was added to your app, then enter the current code.",
        )
    clear_login_failures(username)
    destination = _start_session(username, str(pending.get("next") or ""), "password+new authenticator")
    return render_template("mfa_recovery_codes.html", codes=codes, continue_url=destination)


@app.get("/account/mfa/setup")
@login_required
def account_mfa_setup():
    user = current_user()
    if _mfa_flag(user):
        return redirect(url_for("preferences_page", message="Two-step login is already on."))
    return _mfa_setup_view(action=url_for("account_mfa_enable"), pre_auth=False, username=str(user["username"]))


@app.post("/account/mfa/enable")
@login_required
@audited("mfa_enable")
def account_mfa_enable():
    user = current_user()
    username = str(user["username"])
    allowed, _ = check_login_rate_limits(username)
    if not allowed:
        return redirect(url_for("preferences_page", message="Too many failed attempts. Please wait and try again."))
    codes = _mfa_confirm_setup(username, str(request.form.get("code") or ""))
    if codes is None:
        record_failed_login(username)
        return _mfa_setup_view(
            action=url_for("account_mfa_enable"), pre_auth=False, username=username,
            error="That code was not valid. Make sure the account was added to your app, then enter the current code.",
        )
    refresh_own_session_version(username)
    return render_template("mfa_recovery_codes.html", codes=codes, continue_url=url_for("preferences_page"))


def _mfa_reauthenticate(user) -> str:
    """Re-check password and a code before a sensitive change. Returns an error or ''."""
    username = str(user["username"])
    allowed, _ = check_login_rate_limits(username)
    if not allowed:
        return "Too many failed attempts. Please wait and try again."
    state = mfa_load(username)
    if (
        not state or not state["enabled"]
        or not check_password_hash(user["password_hash"], str(request.form.get("password") or ""))
        or not mfa_check_code(state, str(request.form.get("code") or "")[:40])
    ):
        record_failed_login(username)
        return "Your password or code was not valid."
    return ""


@app.post("/account/mfa/disable")
@login_required
@audited("mfa_disable")
def account_mfa_disable():
    user = current_user()
    if mfa_required_for(user):
        return redirect(url_for("preferences_page", message="Two-step login is required for this account and can't be turned off."))
    error = _mfa_reauthenticate(user)
    if error:
        return redirect(url_for("preferences_page", message=error))
    mfa_disable(str(user["username"]))
    refresh_own_session_version(str(user["username"]))
    return redirect(url_for("preferences_page", message="Two-step login turned off."))


@app.post("/account/mfa/recovery-codes")
@login_required
@audited("mfa_recovery")
def account_mfa_recovery_codes():
    user = current_user()
    error = _mfa_reauthenticate(user)
    if error:
        return redirect(url_for("preferences_page", message=error))
    codes = mfa.new_recovery_codes()
    mfa_replace_recovery(str(user["username"]), codes)
    refresh_own_session_version(str(user["username"]))
    return render_template("mfa_recovery_codes.html", codes=codes, continue_url=url_for("preferences_page"))


@app.post("/admin/users/<username>/mfa/reset")
@admin_required
@audited("mfa_reset")
def admin_reset_user_mfa(username):
    actor = current_user()
    if str(username).strip().lower() == str(actor["username"]).strip().lower():
        return redirect(url_for("admin_page", message="Manage your own two-step login in Preferences."))
    if not _can_manage_user_account(username):
        return redirect(url_for("admin_page", message="You can only manage accounts assigned to you."))
    mfa_disable(str(username)[:150])
    suffix = " They will be asked to set it up again at their next sign-in." if MFA_REQUIRED_MODE != "off" else ""
    return redirect(url_for("admin_page", message=f"Two-step login reset for {username}.{suffix}"))


@app.get("/admin/audit")
@superadmin_required
def audit_page():
    """Superadmins only: browse the security audit log."""
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1
    event = audit.clean(request.args.get("event", ""), 60)
    outcome = audit.clean(request.args.get("outcome", ""), 20)
    who = audit.clean(request.args.get("who", ""))
    per_page = 50
    error = ""
    rows, total = [], 0
    try:
        conn = _audit_connection()
        try:
            rows, total = audit.fetch(conn, postgres=(DATABASE_BACKEND == "postgres"), event=event,
                                      outcome=outcome, who=who, limit=per_page, offset=(page - 1) * per_page)
        finally:
            conn.close()
    except Exception as exc:
        _AUDIT_LOGGER.error("Audit log read failed (%s)", type(exc).__name__)
        error = "The audit log could not be read."
    return render_template(
        "audit_log.html", rows=rows, total=total, page=page, per_page=per_page,
        event=event, outcome=outcome, who=who, event_types=sorted(audit.EVENT_TYPES),
        outcomes=sorted(audit.OUTCOMES), retention_days=AUDIT_RETENTION_DAYS,
        failure_mode=AUDIT_FAILURE_MODE, error=error,
        verify_result=session.pop("audit_verify", None),
    )


@app.post("/admin/audit/verify")
@superadmin_required
def audit_verify():
    """Re-check the tamper-evident chain and show the result on the audit page."""
    try:
        conn = _audit_connection()
        try:
            result = audit.verify(conn, postgres=(DATABASE_BACKEND == "postgres"), key=_audit_key())
        finally:
            conn.close()
    except Exception as exc:
        _AUDIT_LOGGER.error("Audit verification failed (%s)", type(exc).__name__)
        result = {"ok": False, "checked": 0, "other_key_rows": 0, "problem": "The audit log could not be read.", "problem_id": None}
    session["audit_verify"] = result
    return redirect(url_for("audit_page"))


# ------------------------------------------------------------ notifications (#66)
_NOTIFY_LOGGER = logging.getLogger("cardscanner.notifications")
_notify_last_prune = 0.0
_notify_prune_lock = threading.Lock()
NOTIFICATION_VIEWS = {"all", "unread"}


def _notifications_enabled() -> bool:
    """In-app notifications are PostgreSQL only (roadmap #113)."""
    return DATABASE_BACKEND == "postgres"


def _notify_authorize(recipient: str, subject: str) -> bool:
    """May this recipient see this account's collection events?

    Themselves, a superadmin, or the admin who manages that account.
    """
    if str(recipient).casefold() == str(subject).casefold():
        return True
    conn = _account_connection()
    try:
        row = conn.execute(
            "SELECT * FROM app.users WHERE lower(username) = lower(?) AND active", (str(recipient),)
        ).fetchone()
    finally:
        conn.close()
    return bool(row) and _can_manage_user_account(subject, actor=row)


def emit_notification(event: str, recipient: str, title: str, body: str = "", link: str | None = None, *,
                      dedupe_key: str | None = None, subject: str | None = None,
                      expires_in=None) -> int | None:
    """Central entry point for features that want to notify someone.

    Features emit a typed event here and never send Discord messages or e-mail
    themselves. Never raises: a notification problem must not break the action
    that caused it. Returns the notification id, or None when nothing was stored.
    """
    if not _notifications_enabled():
        return None
    try:
        conn = _account_connection()
        try:
            result = notifications.notify(
                conn, event, recipient, title, body, link, dedupe_key=dedupe_key, subject=subject,
                authorize=_notify_authorize, expires_in=expires_in,
            )
            conn.commit()
        finally:
            conn.close()
        return result
    except Exception as exc:  # the message may hold SQL text, so log only the type
        _NOTIFY_LOGGER.error("Notification could not be stored (%s)", type(exc).__name__)
        return None


def _notify_maybe_prune() -> None:
    global _notify_last_prune
    if time.time() - _notify_last_prune < 3600 or not _notify_prune_lock.acquire(blocking=False):
        return
    try:
        _notify_last_prune = time.time()
        conn = _account_connection()
        try:
            notifications.prune(conn, NOTIFICATION_RETENTION_DAYS)
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        _NOTIFY_LOGGER.error("Notification cleanup failed (%s)", type(exc).__name__)
    finally:
        _notify_prune_lock.release()


def notifications_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not _notifications_enabled():
            if request.path.startswith("/api/"):
                return jsonify({"success": False, "error": "Notifications require PostgreSQL mode."}), 503
            return redirect(url_for("preferences_page", message="Notifications need the PostgreSQL database mode."))
        return view(*args, **kwargs)
    return wrapped


def _display_time(value) -> str:
    if not value:
        return ""
    try:
        from zoneinfo import ZoneInfo
        value = value.astimezone(ZoneInfo(DISPLAY_TIMEZONE))
    except Exception:
        value = value.astimezone(timezone.utc)
    return value.strftime("%b %d, %Y %I:%M %p").replace(" 0", " ")


def _notification_filters() -> tuple[str, str, str, int]:
    view = request.values.get("view", "all")
    view = view if view in NOTIFICATION_VIEWS else "all"
    category = request.values.get("category", "")
    category = category if category in notifications.CATEGORY_LABELS else ""
    event = request.values.get("event", "")
    event = event if event in notifications.EVENTS else ""
    try:
        page = max(1, int(request.values.get("page", "1")))
    except ValueError:
        page = 1
    return view, category, event, page


@app.get("/notifications")
@login_required
@notifications_required
def notifications_page():
    """The signed-in user's notification center and preferences."""
    name = str(current_user()["username"])
    view, category, event, page = _notification_filters()
    per_page = 25
    conn = _account_connection()
    try:
        rows, total = notifications.list_notifications(
            conn, name, unread_only=(view == "unread"), category=category or None,
            event=event or None, limit=per_page, offset=(page - 1) * per_page)
        unread = notifications.unread_count(conn, name)
        prefs = notifications.get_preferences(conn, name)
    finally:
        conn.close()
    for row in rows:
        row["when"] = _display_time(row["updated_at"])
        row["label"] = notifications.EVENTS[row["event_type"]].label if row["event_type"] in notifications.EVENTS else row["event_type"]
    _notify_maybe_prune()
    return render_template(
        "notifications.html", rows=rows, total=total, unread=unread, page=page, per_page=per_page,
        view=view, category=category, event=event, prefs=prefs,
        events=list(notifications.event_catalog()), categories=notifications.CATEGORY_LABELS,
        available_channels=notifications.AVAILABLE_CHANNELS, channels=notifications.CHANNELS,
        can_announce=is_superadmin_user(current_user()), retention_days=NOTIFICATION_RETENTION_DAYS,
        message=request.args.get("message", ""),
    )


@app.get("/api/notifications")
@login_required
@notifications_required
def api_notifications():
    """JSON list of the signed-in user's notifications, newest first."""
    name = str(current_user()["username"])
    try:
        limit = int(request.args.get("limit", notifications.DEFAULT_PAGE_SIZE))
        offset = int(request.args.get("offset", "0"))
    except ValueError:
        return jsonify({"success": False, "error": "limit and offset must be numbers"}), 400
    unread_only = request.args.get("status", "all") == "unread"
    conn = _account_connection()
    try:
        rows, total = notifications.list_notifications(conn, name, unread_only=unread_only, limit=limit, offset=offset)
        unread = notifications.unread_count(conn, name)
    finally:
        conn.close()
    items = [{
        "id": r["id"], "event_type": r["event_type"], "category": r["category"], "title": r["title"],
        "body": r["body"], "link": r["link"], "occurrences": r["occurrences"],
        "read": r["read_at"] is not None, "updated_at": r["updated_at"].isoformat(),
    } for r in rows]
    return jsonify({"success": True, "total": total, "unread": unread, "notifications": items})


@app.get("/api/notifications/unread-count")
@login_required
@notifications_required
def api_notifications_unread_count():
    name = str(current_user()["username"])
    conn = _account_connection()
    try:
        count = notifications.unread_count(conn, name)
    finally:
        conn.close()
    return jsonify({"success": True, "unread": count})


def _notification_redirect(message: str = ""):
    view, category, event, page = _notification_filters()
    args = {"view": view, "page": page}
    if category:
        args["category"] = category
    if event:
        args["event"] = event
    if message:
        args["message"] = message
    return redirect(url_for("notifications_page", **args))


@app.post("/notifications/<int:notification_id>/read")
@login_required
@notifications_required
def notification_read(notification_id: int):
    name = str(current_user()["username"])
    conn = _account_connection()
    try:
        found = notifications.mark_read(conn, name, notification_id)
        conn.commit()
    finally:
        conn.close()
    # Same answer whether it is missing or belongs to someone else.
    return _notification_redirect("" if found else "That notification is no longer available.")


@app.post("/notifications/<int:notification_id>/dismiss")
@login_required
@notifications_required
def notification_dismiss(notification_id: int):
    name = str(current_user()["username"])
    conn = _account_connection()
    try:
        found = notifications.dismiss(conn, name, notification_id)
        conn.commit()
    finally:
        conn.close()
    return _notification_redirect("" if found else "That notification is no longer available.")


@app.post("/notifications/read-all")
@login_required
@notifications_required
def notifications_read_all():
    name = str(current_user()["username"])
    conn = _account_connection()
    try:
        count = notifications.mark_all_read(conn, name)
        conn.commit()
    finally:
        conn.close()
    return _notification_redirect(f"Marked {count} notification{'' if count == 1 else 's'} as read.")


@app.post("/account/notification-preferences")
@login_required
@notifications_required
def account_notification_preferences():
    """Save which events reach the signed-in user, per channel."""
    name = str(current_user()["username"])
    conn = _account_connection()
    try:
        notifications.set_preferences(conn, name, notifications.parse_preference_form(request.form))
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("notifications_page", message="Notification preferences saved.") + "#preferences")


@app.post("/admin/announcements")
@superadmin_required
@notifications_required
def admin_create_announcement():
    """Superadmins only: send a server-wide announcement to every active account."""
    actor = str(current_user()["username"])
    title = request.form.get("title", "")
    body = request.form.get("body", "")
    days_raw = request.form.get("expires_days", "").strip()
    expires_in = None
    if days_raw:
        try:
            days = int(days_raw)
        except ValueError:
            days = 0
        if not 1 <= days <= 365:
            return redirect(url_for("notifications_page", message="Expiry must be between 1 and 365 days."))
        expires_in = timedelta(days=days)
    if not notifications.clean_text(title, notifications.MAX_TITLE):
        return redirect(url_for("notifications_page", message="An announcement needs a title."))
    conn = _account_connection()
    try:
        count = notifications.announce(conn, title, body, expires_in=expires_in)
        conn.commit()
    finally:
        conn.close()
    audit_event("announcement_created", actor=actor, details={"recipients": count})
    return redirect(url_for("notifications_page", message=f"Announcement sent to {count} account{'' if count == 1 else 's'}."))


@app.post("/logout")
def logout():
    who = str(session.get("username") or "")
    if who:
        audit_event("logout", actor=who, target=who)
    session.clear()
    return redirect(url_for("login"))


def _mfa_recovery_left(user) -> int:
    if not _mfa_flag(user):
        return 0
    state = mfa_load(str(user["username"]))
    return len(state["recovery"]) if state else 0


@app.get("/preferences")
@login_required
def preferences_page():
    """Show account, scanner, and browser-local display preferences."""
    user = current_user()
    mfa_state = mfa_load(str(user["username"])) if _mfa_flag(user) else None
    recovery_raw = str(mfa_state["recovery_raw"] or "").strip() if mfa_state else ""
    recovery_needs_rotation = bool(
        mfa_state
        and int(mfa_state["recovery_version"]) < MFA_RECOVERY_VERSION_CURRENT
        and recovery_raw not in {"", "[]", "null"}
    )
    return render_template(
        "preferences.html",
        postgres_mode=(DATABASE_BACKEND == "postgres"),
        collection_is_public=bool(user["collection_is_public"]),
        scanner_vending_default=bool(user["scanner_vending_default"]),
        mfa_enabled=_mfa_flag(user),
        mfa_required=mfa_required_for(user),
        mfa_recovery_left=_mfa_recovery_left(user),
        mfa_recovery_needs_rotation=recovery_needs_rotation,
        message=request.args.get("message", ""),
    )


@app.post("/account/scanner-vending-default")
@login_required
@audited("scanner_vending_default")
def set_scanner_vending_default():
    """Update only the signed-in account's default vending mark."""
    user = current_user()
    if not user:
        return redirect(url_for("preferences_page", message="Please sign in again."))

    enabled = request.form.get("scanner_vending_default") == "1"
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database

        conn = connect_app_database()
        try:
            conn.execute(
                "UPDATE app.users SET scanner_vending_default = ? WHERE lower(username) = lower(?)",
                (enabled, str(user["username"])),
            )
            conn.commit()
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        try:
            ensure_people_and_auth(conn)
            conn.execute(
                "UPDATE users SET scanner_vending_default = ? WHERE username = ?",
                (1 if enabled else 0, str(user["username"])),
            )
            conn.commit()
        finally:
            conn.close()

    g._current_user = None
    message = (
        "New desktop scans will be marked for vending by default."
        if enabled else
        "New desktop scans will not be marked for vending by default."
    )
    return redirect(url_for("preferences_page", message=message))


@app.post("/account/collection-visibility")
@login_required
@audited("visibility")
def set_collection_visibility():
    """Allow each signed-in account to change only its own collection visibility."""
    user = current_user()
    if not user or user["person_id"] is None:
        return redirect(url_for("preferences_page", message="Your account has no assigned collection."))

    is_public = request.form.get("is_public") == "1"
    person_id = int(user["person_id"])
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database

        conn = connect_app_database()
        try:
            conn.execute(
                "UPDATE app.people SET is_public = ? WHERE id = ?",
                (is_public, person_id),
            )
            conn.commit()
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        try:
            ensure_people_and_auth(conn)
            conn.execute(
                "UPDATE people SET is_public = ? WHERE id = ?",
                (1 if is_public else 0, person_id),
            )
            conn.commit()
        finally:
            conn.close()

    g._current_user = None
    return redirect(
        url_for(
            "preferences_page",
            message="Your collection is now public." if is_public else "Your collection is now private.",
        )
    )


@app.get("/analytics")
@login_required
def analytics_page():
    """Show aggregate and personal totals without exposing other owners' values."""
    owner_totals, owner_counts, grand_total, global_finish_totals, _, _ = inventory_summary(
        "", "", "", "date", "desc"
    )
    user = current_user()
    personal_total = None
    personal_counts = None
    if user:
        if DATABASE_BACKEND == "postgres" and user["person_id"] is not None:
            # The normalized collection link is the ownership boundary for
            # both current analytics and historical snapshots. Do not infer
            # ownership from a mutable display label.
            from postgres.postgres_app_db import connect_app_database
            from postgres.postgres_inventory import fetch_inventory_summary_rows

            person_id = int(user["person_id"])
            personal_total = 0.0
            personal_counts = {"normal": 0, "foil": 0}
            personal_rows_conn = connect_app_database()
            try:
                personal_rows = fetch_inventory_summary_rows(
                    personal_rows_conn, "", "", "", "date", "desc"
                )
            finally:
                personal_rows_conn.close()

            prices = get_tcg_prices()
            for source in personal_rows:
                row = dict(source)
                if row.get("person_id") is None or int(row["person_id"]) != person_id:
                    continue
                finish = finish_count_bucket(row.get("finish"))
                quantity = parse_qty(row.get("quantity"))
                personal_total += card_value(row, prices)[2] * quantity
                personal_counts[finish] += quantity
            personal_total = round(personal_total, 2)
        else:
            person_name = str(user["person_name"] or "").strip()
            personal_total = owner_totals.get(person_name) if person_name else None
            personal_counts = owner_counts.get(person_name, {"normal": 0, "foil": 0}) if person_name else None
    return render_template(
        "analytics.html",
        grand_total=grand_total,
        global_finish_totals=global_finish_totals,
        personal_total=personal_total,
        personal_counts=personal_counts,
        postgres_mode=(DATABASE_BACKEND == "postgres"),
    )


@app.get("/api/analytics/history")
@login_required
def analytics_history_api():
    """Return aggregate history and only the signed-in account's own collection history."""
    response_status = 200
    if DATABASE_BACKEND != "postgres":
        payload = {
            "available": False,
            "reason": "postgres_required",
            "message": "Historical collection snapshots require PostgreSQL mode.",
        }
    else:
        user = current_user()
        username = str(user["username"] or "").strip() if user else ""
        if not username:
            payload = {"available": False, "reason": "account_unavailable"}
            response_status = 503
        else:
            try:
                from postgres.collection_snapshots import fetch_analytics_history

                payload = fetch_analytics_history(
                    username=username,
                    range_key=request.args.get("range", "1y"),
                )
            except ValueError:
                payload = {"available": False, "reason": "invalid_range"}
                response_status = 400
            except Exception:
                app.logger.exception("Could not load collection analytics history")
                payload = {
                    "available": False,
                    "reason": "history_unavailable",
                    "message": "Collection history is temporarily unavailable.",
                }
                response_status = 503

    response = jsonify(payload)
    response.status_code = response_status
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Cookie"
    return response


@app.get("/help/search")
@login_required
def search_guide():
    """Show the supported local inventory and vending search syntax."""
    return render_template("search_guide.html", postgres_mode=(DATABASE_BACKEND == "postgres"))


def _diagnostic_timestamp(value):
    """Parse a stored timestamp as UTC without exposing its original payload."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError, OverflowError):
            return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _server_diagnostic(*, configured=True, last_attempt_at=None, last_success_at=None,
                       failed=False, stale_after=None, state_override=None):
    """Build a safe diagnostic summary; raw exception and credential text never passes through."""
    attempt = _diagnostic_timestamp(last_attempt_at)
    success = _diagnostic_timestamp(last_success_at)
    now = datetime.now(timezone.utc)
    if state_override:
        state = state_override
    elif not configured:
        state = "not_configured"
    elif failed:
        state = "failed"
    elif success is None:
        state = "not_yet_run"
    elif stale_after is not None and now - success.astimezone(timezone.utc) > stale_after:
        state = "stale"
    else:
        state = "healthy"
    labels = {
        "not_configured": "Not configured", "not_yet_run": "Not yet run",
        "stale": "Stale", "failed": "Failed", "healthy": "Healthy",
        "disabled": "Disabled",
    }
    messages = {
        "not_configured": "This integration is not configured.",
        "not_yet_run": "No successful operation has been recorded yet.",
        "stale": "The last successful operation is older than its expected refresh interval. Check the worker and its schedule.",
        "failed": "The latest operation failed or was incomplete. Review the relevant application or updater logs; sensitive details are not shown here.",
        "healthy": "A recent successful operation was verified.",
        "disabled": "Notifications are configured but intentionally disabled.",
    }
    age = None
    if success is not None:
        elapsed = max(0, int((now - success.astimezone(timezone.utc)).total_seconds()))
        if elapsed < 90:
            age = "Just now"
        elif elapsed < 3600:
            age = f"{elapsed // 60} minutes ago"
        elif elapsed < 86400:
            age = f"{elapsed // 3600} hours ago"
        else:
            age = f"{elapsed // 86400} days ago"
    return {
        "state": state, "label": labels.get(state, "Unknown"),
        "message": messages.get(state, "Status could not be determined."),
        "last_attempt_at": attempt.isoformat() if attempt else None,
        "last_success_at": success.isoformat() if success else None,
        "age": age,
    }


def _server_database_diagnostic():
    checked_at = datetime.now(timezone.utc).isoformat()
    if DATABASE_BACKEND == "postgres" and not os.environ.get("CARD_SCANNER_POSTGRES_DSN", "").strip():
        return _server_diagnostic(configured=False)
    conn = None
    try:
        if DATABASE_BACKEND == "postgres":
            from postgres.postgres_app_db import connect_app_database
            conn = connect_app_database()
        else:
            conn = connect_inventory()
        if not conn.execute("SELECT 1 AS ready").fetchone():
            raise RuntimeError("Database readiness query returned no result")
        return _server_diagnostic(last_attempt_at=checked_at, last_success_at=checked_at)
    except Exception:
        app.logger.exception("Server Info database readiness check failed")
        return _server_diagnostic(last_attempt_at=checked_at, failed=True)
    finally:
        if conn is not None:
            conn.close()


def _server_scanner_diagnostic():
    checked_at = datetime.now(timezone.utc).isoformat()
    conn = None
    last_scan = None
    query_failed = False
    try:
        if DATABASE_BACKEND == "postgres":
            from postgres.postgres_app_db import connect_app_database
            conn = connect_app_database()
            row = conn.execute(
                "SELECT MAX(scan_time) AS last_success FROM app.inventory WHERE game_id = 'mtg'"
            ).fetchone()
        else:
            conn = connect_inventory()
            row = conn.execute(
                "SELECT MAX(scan_time) AS last_success FROM inventory"
            ).fetchone()
        if row:
            last_scan = row["last_success"]
    except Exception:
        app.logger.exception("Server Info scanner activity check failed")
        query_failed = True
    finally:
        if conn is not None:
            conn.close()
    if query_failed:
        return _server_diagnostic(last_attempt_at=checked_at, failed=True)
    if last_scan is None:
        return _server_diagnostic(last_attempt_at=checked_at)
    return _server_diagnostic(last_attempt_at=last_scan, last_success_at=last_scan,
                              stale_after=timedelta(days=30))


def _server_snapshot_diagnostic():
    if DATABASE_BACKEND != "postgres":
        return _server_diagnostic(configured=False)
    checked_at = datetime.now(timezone.utc).isoformat()
    conn = None
    try:
        from postgres.postgres_app_db import connect_app_database
        conn = connect_app_database()
        row = conn.execute(
            """SELECT MAX(captured_at) AS last_success
               FROM app.collection_value_snapshots WHERE scope = 'combined'"""
        ).fetchone()
        latest = row["last_success"] if row else None
        return _server_diagnostic(last_attempt_at=latest, last_success_at=latest,
                                  stale_after=timedelta(hours=48))
    except Exception:
        app.logger.exception("Server Info collection snapshot check failed")
        return _server_diagnostic(last_attempt_at=checked_at, failed=True)
    finally:
        if conn is not None:
            conn.close()


def _build_server_diagnostics(price_meta, catalog_meta, postgres_catalog_status):
    """Summarize verified checks and persisted worker outcomes without exposing secrets."""
    if postgres_catalog_status is not None:
        catalog_attempt = postgres_catalog_status.get("last_attempt_at")
        catalog_success = postgres_catalog_status.get("last_success_at")
        catalog_failed = bool(postgres_catalog_status.get("last_error"))
        catalog_configured = bool(postgres_catalog_status.get("configured", True))
    else:
        catalog_attempt = catalog_meta.get("last_attempt_at") or catalog_meta.get("synced_at")
        catalog_failed = bool(
            catalog_meta.get("last_error_code")
            or catalog_meta.get("last_error")
            or catalog_meta.get("failures")
            or catalog_meta.get("success") is False
        )
        catalog_success = catalog_meta.get("last_success_at")
        # Older SQLite metadata recorded only synced_at; accept it unless a failure is recorded.
        if catalog_success is None and not catalog_failed:
            catalog_success = catalog_meta.get("synced_at")
        catalog_configured = True
    catalog = _server_diagnostic(
        configured=catalog_configured, last_attempt_at=catalog_attempt,
        last_success_at=catalog_success, failed=catalog_failed,
        stale_after=timedelta(hours=48),
    )
    price_attempt = price_meta.get("last_attempt_at") or price_meta.get("synced_at")
    price_success = price_meta.get("last_success_at")
    if not price_success and not price_meta.get("failures") and not price_meta.get("last_error_code"):
        price_success = price_meta.get("synced_at")
    prices = _server_diagnostic(
        last_attempt_at=price_attempt, last_success_at=price_success,
        failed=bool(price_meta.get("last_error_code") or price_meta.get("failures")),
        stale_after=timedelta(hours=6),
    )
    notification = price_meta.get("notification_delivery")
    if not isinstance(notification, dict):
        notification = {}
    if not DISCORD_WEBHOOK_URL:
        notifications = _server_diagnostic(configured=False)
    elif not PRICE_ALERT_ENABLED:
        notifications = _server_diagnostic(state_override="disabled")
    elif notification.get("last_error_code"):
        notifications = _server_diagnostic(
            last_attempt_at=notification.get("last_attempt_at"),
            last_success_at=notification.get("last_success_at"), failed=True,
        )
    elif notification.get("last_attempt_success") is True:
        notifications = _server_diagnostic(
            last_attempt_at=notification.get("last_attempt_at"),
            last_success_at=notification.get("last_success_at"),
        )
    elif notification.get("last_attempt_at"):
        notifications = _server_diagnostic(
            last_attempt_at=notification.get("last_attempt_at"),
            last_success_at=notification.get("last_success_at"), failed=True,
        )
    else:
        notifications = _server_diagnostic()
    return {
        "database": _server_database_diagnostic(), "catalog": catalog,
        "prices": prices, "scanner": _server_scanner_diagnostic(),
        "notifications": notifications, "snapshots": _server_snapshot_diagnostic(),
    }


@app.get("/admin/server-info")
@admin_required
def server_info_page():
    """Show operational metadata to administrators without exposing secrets or hosts."""
    postgres_scryfall_status = None
    if DATABASE_BACKEND == "postgres":
        try:
            from postgres.postgres_scryfall_updater import fetch_sync_status
            postgres_scryfall_status = fetch_sync_status()
        except Exception:
            app.logger.exception("Could not load PostgreSQL Scryfall sync status")
            postgres_scryfall_status = {
                "configured": True,
                "last_success_at": None,
                "source_revision": {},
                "import_counts": {},
                "last_error": "Unable to read PostgreSQL Scryfall sync status.",
            }
    price_meta = get_price_meta()
    catalog_meta = get_scryfall_catalog_meta()
    return render_template(
        "server_info.html",
        diagnostics=_build_server_diagnostics(price_meta, catalog_meta, postgres_scryfall_status),
        price_meta=price_meta,
        scryfall_catalog_meta=catalog_meta,
        scryfall_bulk_meta=get_scryfall_bulk_meta(),
        postgres_scryfall_status=postgres_scryfall_status,
        price_history_days=PRICE_HISTORY_DAYS,
        postgres_mode=(DATABASE_BACKEND == "postgres"),
        display_timezone=DISPLAY_TIMEZONE,
        discord_configured=bool(DISCORD_WEBHOOK_URL),
        price_alert_enabled=PRICE_ALERT_ENABLED,
    )


@app.get("/admin")
@admin_required
def admin_page():
    postgres_mode = DATABASE_BACKEND == "postgres"

    if postgres_mode:
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_admin import fetch_admin_page_data

        conn = connect_app_database()
        try:
            people, users = fetch_admin_page_data(
                conn,
                username=str(current_user()["username"]),
                superadmin=is_superadmin_user(current_user()),
            )
            managers = conn.execute(
                'SELECT username, is_superadmin FROM app.users WHERE (is_admin IS TRUE OR is_superadmin IS TRUE) AND active IS TRUE ORDER BY lower(username) COLLATE "C"'
            ).fetchall()
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        ensure_people_and_auth(conn)
        people = conn.execute(
            """
            SELECT
                p.id, p.name, p.active, p.created_at,
                COALESCE(
                    (
                        SELECT SUM(IFNULL(i.quantity, 1))
                        FROM inventory i
                        WHERE IFNULL(i.owner, 'Me') = p.name
                    ),
                    0
                ) AS card_count
            FROM people p
            ORDER BY p.active DESC, p.name COLLATE NOCASE
            """
        ).fetchall()
        users = conn.execute(
            """
            SELECT
                u.username, u.is_admin, u.role, u.is_superadmin, u.active,
                u.created_at, u.last_login_at, u.person_id, u.manager_username,
                p.name AS person_name
            FROM users u
            LEFT JOIN people p ON p.id = u.person_id
            WHERE (? = 1 OR lower(u.username) = lower(?) OR (lower(u.manager_username) = lower(?) AND lower(u.role) IN ('user', 'member')))
            ORDER BY u.is_superadmin DESC, u.username COLLATE NOCASE
            """,
            (1 if is_superadmin_user(current_user()) else 0, current_user()["username"], current_user()["username"]),
        ).fetchall()
        users = [dict(account) for account in users]
        managers = conn.execute(
            "SELECT username, is_superadmin FROM users WHERE (is_admin=1 OR is_superadmin=1) AND active=1 ORDER BY username COLLATE NOCASE"
        ).fetchall()
        conn.close()

    manageable_people_ids = _manageable_person_ids(current_user())
    assignable_people_ids = set(manageable_people_ids)
    assign_conn = _account_connection()
    try:
        unassigned = assign_conn.execute(
            f"""SELECT p.id FROM {_account_table('people')} p
                WHERE NOT EXISTS (
                    SELECT 1 FROM {_account_table('users')} u
                    WHERE u.person_id=p.id
                )"""
        ).fetchall()
        unassigned_people_ids = {int(row["id"]) for row in unassigned}
        if is_admin_user(current_user()) and not is_superadmin_user(current_user()):
            assignable_people_ids.update(unassigned_people_ids)
    finally:
        assign_conn.close()
    people = [person for person in people if int(person["id"]) in assignable_people_ids]
    return render_template(
        "admin.html",
        people=people,
        users=users,
        account_people=[
            person for person in people
            if person["active"] and int(person["id"]) in unassigned_people_ids
        ],
        account_people_all=people,
        managers=managers,
        admin_user=current_admin(),
        current_role=str(current_user()["role"] or "user").lower(),
        admin_is_superadmin=is_superadmin_user(current_user()),
        message=request.args.get("message", ""),
        display_timezone=DISPLAY_TIMEZONE,
        price_history_days=PRICE_HISTORY_DAYS,
        discord_configured=bool(DISCORD_WEBHOOK_URL),
        price_alert_enabled=PRICE_ALERT_ENABLED,
        alert_lookback_days=PRICE_ALERT_LOOKBACK_DAYS,
        alert_cooldown_days=PRICE_ALERT_COOLDOWN_DAYS,
        alert_min_dollars=PRICE_ALERT_MIN_DOLLARS,
        alert_min_percent=PRICE_ALERT_MIN_PERCENT,
        alert_min_owned_gain=PRICE_ALERT_MIN_OWNED_VALUE_GAIN,
        scryfall_bulk_meta=get_scryfall_bulk_meta(),
        postgres_mode=postgres_mode,
    )


def _like_pattern(value: str) -> str:
    """Return a simple contains pattern while preventing wildcard characters from acting as wildcards."""
    safe = value.replace("%", "").replace("_", "")
    return f"%{safe}%"


def _prefix_pattern(value: str) -> str:
    """Return a simple prefix pattern while preventing wildcard characters from acting as wildcards."""
    safe = value.replace("%", "").replace("_", "")
    return f"{safe}%"


def build_inventory_search_index(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build a compact client-side autocomplete index from all owned printings.

    Keeping this index in the rendered page makes main-page predictive search
    independent of a second AJAX request. Alternate names are included.
    """
    merged: dict[str, dict[str, Any]] = {}
    for item in rows:
        sid = str(item.get("scryfall_id") or "").strip()
        if not sid:
            continue
        entry = merged.get(sid)
        if entry is None:
            entry = {
                "scryfall_id": sid,
                "name": item.get("name") or "",
                "set_code": item.get("set_code") or "",
                "collector_number": item.get("collector_number") or "",
                "quantity": 0,
                "alternate_names": [],
                "image_url": item.get("image_url"),
            }
            merged[sid] = entry
        entry["quantity"] += int(item.get("quantity") or 0)
        for alias in str(item.get("alternate_names") or "").split(" · "):
            alias = alias.strip()
            if alias and alias.casefold() not in {a.casefold() for a in entry["alternate_names"]}:
                entry["alternate_names"].append(alias)
        if not entry.get("image_url") and item.get("image_url"):
            entry["image_url"] = item.get("image_url")
    return list(merged.values())

def _catalog_search_results(q: str, limit: int = 12) -> list[dict[str, Any]]:
    if not q:
        return []

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_catalog_search import fetch_catalog_search_results

        try:
            conn = connect_app_database()
            try:
                return fetch_catalog_search_results(conn, q, limit=limit)
            finally:
                conn.close()
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(f"Card catalog search failed: {exc}") from exc

    if not DB_ART.exists():
        return []

    contains = _like_pattern(q)
    prefix = _prefix_pattern(q)
    limit = max(1, min(int(limit), 40))
    try:
        conn = sqlite3.connect(DB_ART)
        conn.row_factory = sqlite3.Row
        cols = "scryfall_id, name, set_code, rarity, tcgplayer_id, collector_number"
        rows = conn.execute(
            f"""SELECT {cols},
                       CASE
                         WHEN name LIKE ? COLLATE NOCASE THEN 0
                         WHEN set_code LIKE ? COLLATE NOCASE THEN 1
                         WHEN collector_number LIKE ? COLLATE NOCASE THEN 2
                         ELSE 3
                       END AS match_rank
                FROM card_art
                WHERE name LIKE ? COLLATE NOCASE
                   OR set_code LIKE ? COLLATE NOCASE
                   OR collector_number LIKE ? COLLATE NOCASE
                ORDER BY match_rank, name COLLATE NOCASE, set_code COLLATE NOCASE, collector_number COLLATE NOCASE
                LIMIT ?""",
            (prefix, prefix, prefix, contains, contains, contains, limit),
        ).fetchall()
        conn.close()
    except sqlite3.Error as exc:
        raise RuntimeError(f"Card catalog search failed: {exc}") from exc

    return [
        {
            "scryfall_id": row["scryfall_id"],
            "name": row["name"],
            "set_code": row["set_code"],
            "rarity": row["rarity"],
            "tcgplayer_id": row["tcgplayer_id"],
            "collector_number": row["collector_number"],
            "image_url": scryfall_image_url(row["scryfall_id"]),
        }
        for row in rows
    ]


@app.get("/admin/catalog_search")
@admin_required
def catalog_search():
    """Search the local card catalog (mtg_art_hashes.db) for manual inventory adds."""
    q = str(request.args.get("q") or "").strip()[:120]
    try:
        results = _catalog_search_results(q, limit=40)
    except RuntimeError:
        app.logger.exception("Card catalog search failed")
        return jsonify({"success": False, "error": "Card catalog search failed. Check the server log."}), 500
    return jsonify({"success": True, "results": results})


@app.get("/admin/catalog_suggest")
@admin_required
def catalog_suggest():
    """Small live-autocomplete search for the manual-add catalog box."""
    q = str(request.args.get("q") or "").strip()[:80]
    if len(q) < 2:
        return jsonify({"success": True, "results": []})
    try:
        results = _catalog_search_results(q, limit=10)
    except RuntimeError:
        app.logger.exception("Card catalog suggestions failed")
        return jsonify({"success": False, "error": "Card catalog search failed. Check the server log."}), 500
    return jsonify({"success": True, "results": results})


@app.get("/search_suggest")
@admin_required
def search_suggest():
    """Small, owner-scoped autocomplete endpoint; the main page no longer embeds the full index."""
    q = str(request.args.get("q") or "").strip()[:80]
    owner = _effective_inventory_owner(
        current_user(), request.args.get("owner", "")
    )
    if len(q) < 2:
        return jsonify({"success": True, "results": []})

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_inventory_search import fetch_inventory_search_suggestions

        conn = connect_app_database()
        try:
            results = fetch_inventory_search_suggestions(
                conn,
                q,
                owner=owner,
                limit=12,
            )
        finally:
            conn.close()

        return jsonify({"success": True, "results": results})

    contains = _like_pattern(q)
    prefix = _prefix_pattern(q)
    conn = connect_inventory()
    join_sql = attach_art_join(conn)
    owner_sql = " AND IFNULL(i.owner, 'Me') = ? COLLATE NOCASE" if owner else ""
    params = [contains, prefix, prefix, prefix, prefix, prefix, contains, contains, contains, contains]
    if owner:
        params.append(owner)
    try:
        rows = conn.execute(
            f"""SELECT i.scryfall_id, i.name, i.set_code,
                      COALESCE(i.collector_number, a.collector_number) AS collector_number,
                      SUM(COALESCE(i.quantity,1)) AS total_quantity,
                      COALESCE((SELECT GROUP_CONCAT(ca.alias, ' · ') FROM card_aliases ca WHERE ca.scryfall_id = i.scryfall_id), '') AS alternate_names,
                      (SELECT ca.alias FROM card_aliases ca WHERE ca.scryfall_id = i.scryfall_id AND ca.alias LIKE ? COLLATE NOCASE ORDER BY CASE WHEN ca.alias LIKE ? COLLATE NOCASE THEN 0 ELSE 1 END, ca.alias COLLATE NOCASE LIMIT 1) AS matched_alias,
                      CASE
                        WHEN i.name LIKE ? COLLATE NOCASE THEN 0
                        WHEN EXISTS (SELECT 1 FROM card_aliases ca2 WHERE ca2.scryfall_id=i.scryfall_id AND ca2.alias LIKE ? COLLATE NOCASE) THEN 1
                        WHEN COALESCE(i.collector_number, a.collector_number) LIKE ? COLLATE NOCASE THEN 2
                        WHEN COALESCE(i.set_code, '') LIKE ? COLLATE NOCASE THEN 3
                        ELSE 4
                      END AS match_rank
               FROM inventory i
               {join_sql}
               WHERE (i.name LIKE ? COLLATE NOCASE
                  OR COALESCE(i.collector_number, a.collector_number) LIKE ? COLLATE NOCASE
                  OR COALESCE(i.set_code, '') LIKE ? COLLATE NOCASE
                  OR EXISTS (SELECT 1 FROM card_aliases ca3 WHERE ca3.scryfall_id=i.scryfall_id AND ca3.alias LIKE ? COLLATE NOCASE)){owner_sql}
               GROUP BY i.scryfall_id, i.name, i.set_code,
                        COALESCE(i.collector_number, a.collector_number)
               ORDER BY match_rank, i.name COLLATE NOCASE, i.set_code COLLATE NOCASE,
                        COALESCE(i.collector_number, a.collector_number) COLLATE NOCASE
               LIMIT 12""",
            params,
        ).fetchall()
    finally:
        conn.close()

    return jsonify({
        "success": True,
        "results": [
            {
                "scryfall_id": row["scryfall_id"], "name": row["name"],
                "set_code": row["set_code"], "collector_number": row["collector_number"],
                "quantity": int(row["total_quantity"] or 0),
                "alternate_names": row["alternate_names"] or "",
                "matched_alias": row["matched_alias"],
                "image_url": scryfall_image_url(row["scryfall_id"]),
            }
            for row in rows
        ],
    })


@app.get("/admin/aliases")
@admin_required
def list_aliases():
    scryfall_id = str(request.args.get("scryfall_id") or "").strip()
    if not scryfall_id:
        return jsonify({"success": True, "aliases": []})

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_aliases import fetch_aliases

        conn = connect_app_database()
        try:
            rows = fetch_aliases(conn, scryfall_id)
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        try:
            rows = conn.execute(
                """
                SELECT id, alias, created_at
                FROM card_aliases
                WHERE scryfall_id = ?
                ORDER BY alias COLLATE NOCASE
                """,
                (scryfall_id,),
            ).fetchall()
            rows = [dict(row) for row in rows]
        finally:
            conn.close()

    return jsonify({"success": True, "aliases": rows})


@app.post("/admin/aliases")
@admin_required
def add_alias():
    scryfall_id = str(request.form.get("scryfall_id") or "").strip()[:80]
    alias = " ".join(str(request.form.get("alias") or "").strip().split())[:200]
    if not scryfall_id or not alias:
        return redirect(
            url_for("admin_page", message="Choose a card and enter an alternate name.")
        )

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_aliases import add_alias as add_postgres_alias

        conn = connect_app_database()
        try:
            exists = add_postgres_alias(conn, scryfall_id, alias)
            if not exists:
                return redirect(
                    url_for("admin_page", message="That card is not in your inventory.")
                )
            conn.commit()
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        try:
            # Require the card to exist in inventory so aliases cannot become orphaned.
            exists = conn.execute(
                "SELECT 1 FROM inventory WHERE scryfall_id = ? LIMIT 1",
                (scryfall_id,),
            ).fetchone()
            if not exists:
                return redirect(
                    url_for("admin_page", message="That card is not in your inventory.")
                )
            conn.execute(
                "INSERT OR IGNORE INTO card_aliases(scryfall_id, alias) VALUES (?,?)",
                (scryfall_id, alias),
            )
            conn.commit()
        finally:
            conn.close()

    return redirect(
        url_for("admin_page", message=f"Alternate name added: {alias}")
    )


@app.delete("/admin/aliases/<int:alias_id>")
@admin_required
def delete_alias(alias_id: int):
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_aliases import delete_alias as delete_postgres_alias

        conn = connect_app_database()
        try:
            deleted = delete_postgres_alias(conn, alias_id)
            conn.commit()
        finally:
            conn.close()
        return jsonify({"success": bool(deleted)})

    conn = connect_inventory()
    try:
        cur = conn.execute("DELETE FROM card_aliases WHERE id = ?", (alias_id,))
        conn.commit()
        deleted = cur.rowcount > 0
    finally:
        conn.close()
    return jsonify({"success": deleted})


@app.post("/admin/manual_add")
@admin_required
def manual_add():
    """Add a card directly to inventory, optionally using local catalog metadata."""
    name = str(request.form.get("name") or "").strip()[:200]
    if not name:
        return redirect(url_for("admin_page", message="Card name is required."))

    owner = str(request.form.get("owner") or "").strip()[:100]
    owner_conn = _account_connection()
    try:
        active_owner = owner_conn.execute(
            f"""SELECT 1 FROM {_account_table('people')}
                WHERE lower(name)=lower(?) AND active IS TRUE LIMIT 1""",
            (owner,),
        ).fetchone()
    finally:
        owner_conn.close()
    if not active_owner:
        return redirect(url_for("index", message="Choose an active owner."))
    if not _can_manage_person_name(owner):
        return redirect(url_for("index", message="Choose a collection assigned to your account."))
    finish = normalize_finish(request.form.get("finish"))
    qty_raw = request.form.get("quantity", "1")
    try:
        qty = int(qty_raw)
    except (TypeError, ValueError):
        return redirect(url_for("admin_page", message="Quantity must be a whole number."))
    if qty < 1:
        return redirect(url_for("admin_page", message="Quantity must be at least 1."))

    scryfall_id = str(request.form.get("scryfall_id") or "").strip()
    set_code = str(request.form.get("set_code") or "").strip().upper()[:20]
    collector_number = str(request.form.get("collector_number") or "").strip()[:40] or None
    rarity = str(request.form.get("rarity") or "Common").strip()[:40]
    tcgplayer_id = str(request.form.get("tcgplayer_id") or "").strip()[:40] or None
    price = str(request.form.get("price") or "0.00").strip()[:32]
    location = str(request.form.get("location") or "Free").strip()[:120] or "Free"

    if DATABASE_BACKEND == "postgres":
        conn = None
        try:
            from postgres.postgres_app_db import connect_app_database
            from postgres.postgres_manual_add import add_manual_card

            conn = connect_app_database()
            result = add_manual_card(
                conn,
                name=name,
                owner=owner,
                finish=finish,
                quantity=qty,
                scryfall_id=scryfall_id,
                set_code=set_code,
                collector_number=collector_number,
                rarity=rarity,
                tcgplayer_id=tcgplayer_id,
                price=price,
                location=location,
            )
            if result == "invalid_owner":
                conn.rollback()
                return redirect(
                    url_for("admin_page", message="Choose an active owner.")
                )
            conn.commit()
        except Exception as exc:
            if conn is not None:
                conn.rollback()
            return redirect(
                url_for("admin_page", message=f"Manual add failed: {exc}")
            )
        finally:
            if conn is not None:
                conn.close()
    else:
        conn = connect_inventory()
        try:
            ensure_people_and_auth(conn)
            valid_owner = conn.execute(
                "SELECT 1 FROM people WHERE name = ? AND active=1",
                (owner,),
            ).fetchone()
            if not valid_owner:
                return redirect(
                    url_for("admin_page", message="Choose an active owner.")
                )

            conn.execute("BEGIN IMMEDIATE")
            existing = None
            if scryfall_id:
                existing = conn.execute(
                    """
                    SELECT id, quantity
                    FROM inventory
                    WHERE scryfall_id = ?
                      AND owner = ?
                      AND IFNULL(NULLIF(finish, ''), 'normal') = ?
                      AND COALESCE(location, 'Free') = ?
                      AND deck_id IS NULL
                      AND COALESCE(for_vending, 0) = 0
                    ORDER BY id
                    LIMIT 1
                    """,
                    (scryfall_id, owner, finish, location),
                ).fetchone()

            if existing:
                conn.execute(
                    """
                    UPDATE inventory
                    SET quantity = ?,
                        price = ?,
                        set_code = COALESCE(NULLIF(?, ''), set_code),
                        rarity = COALESCE(NULLIF(?, ''), rarity),
                        collector_number = COALESCE(?, collector_number),
                        tcgplayer_id = COALESCE(?, tcgplayer_id),
                        scan_time = ?
                    WHERE id = ?
                    """,
                    (
                        int(existing["quantity"] or 0) + qty,
                        price,
                        set_code,
                        rarity,
                        collector_number,
                        tcgplayer_id,
                        datetime.now(timezone.utc).isoformat(),
                        existing["id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO inventory (
                        scryfall_id, name, set_code, rarity, price, owner,
                        quantity, scan_time, finish, collector_number,
                        tcgplayer_id, location, for_vending
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        scryfall_id or None,
                        name,
                        set_code,
                        rarity,
                        price,
                        owner,
                        qty,
                        datetime.now(timezone.utc).isoformat(),
                        finish,
                        collector_number,
                        tcgplayer_id,
                        location,
                        0,
                    ),
                )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            return redirect(
                url_for("admin_page", message=f"Manual add failed: {exc}")
            )
        finally:
            conn.close()

    return redirect(
        url_for("admin_page", message=f"Added {qty} × {name} ({finish}).")
    )


@app.post("/admin/people")
@admin_required
def add_person():
    name = str(request.form.get("name") or "").strip()[:100]
    if not name:
        return redirect(url_for("admin_page"))

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_people import add_person as postgres_add_person

        conn = connect_app_database()
        try:
            postgres_add_person(conn, name)
            conn.commit()
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        ensure_people_and_auth(conn)
        try:
            conn.execute("INSERT INTO people(name, active) VALUES (?, 1)", (name,))
            conn.commit()
        except sqlite3.IntegrityError:
            conn.execute("UPDATE people SET active = 1 WHERE name = ?", (name,))
            conn.commit()
        finally:
            conn.close()

    return redirect(url_for("admin_page", message=f"Added {name}"))


@app.post("/admin/people/<int:person_id>/rename")
@admin_required
def rename_person(person_id: int):
    if not _can_manage_person_name(_person_name_by_id(person_id)):
        return redirect(url_for("admin_page", message="You can only rename collections you manage."))
    name = str(request.form.get("name") or "").strip()[:100]
    if name:
        if DATABASE_BACKEND == "postgres":
            from postgres.postgres_app_db import connect_app_database
            from postgres.postgres_people import rename_person as postgres_rename_person

            conn = connect_app_database()
            try:
                postgres_rename_person(conn, person_id, name)
                conn.commit()
            finally:
                conn.close()
        else:
            conn = connect_inventory()
            try:
                old = conn.execute(
                    "SELECT name FROM people WHERE id = ?",
                    (person_id,),
                ).fetchone()
                conn.execute(
                    "UPDATE people SET name = ? WHERE id = ?",
                    (name, person_id),
                )
                if old:
                    conn.execute(
                        "UPDATE inventory SET owner = ? WHERE owner = ?",
                        (name, old["name"]),
                    )
                conn.commit()
            except sqlite3.IntegrityError:
                pass
            finally:
                conn.close()

    return redirect(url_for("admin_page"))


@app.post("/admin/people/<int:person_id>/toggle")
@admin_required
def toggle_person(person_id: int):
    if not _can_manage_person_name(_person_name_by_id(person_id)):
        return redirect(url_for("admin_page", message="You can only change collections you manage."))
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_people import toggle_person as postgres_toggle_person

        conn = connect_app_database()
        try:
            postgres_toggle_person(conn, person_id)
            conn.commit()
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        try:
            row = conn.execute(
                "SELECT active FROM people WHERE id = ?",
                (person_id,),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE people SET active = ? WHERE id = ?",
                    (0 if row["active"] else 1, person_id),
                )
                conn.commit()
        finally:
            conn.close()

    return redirect(url_for("admin_page"))


@app.post("/admin/people/<int:person_id>/delete")
@admin_required
def delete_person(person_id: int):
    """Delete a person without discarding inventory or account relationships."""
    source_person_name = _person_name_by_id(person_id)
    if not _can_manage_person_name(source_person_name):
        return redirect(url_for("admin_page", message="You can only delete collections you manage."))
    owner_conn = _account_connection()
    try:
        assigned_account = owner_conn.execute(
            f"SELECT username FROM {_account_table('users')} WHERE person_id=? LIMIT 1",
            (person_id,),
        ).fetchone()
    finally:
        owner_conn.close()
    if assigned_account:
        return redirect(url_for(
            "admin_page",
            message=f"{source_person_name} is the collection owned by {assigned_account['username']}. Delete that account before deleting its collection.",
        ))
    transfer_to = " ".join(
        str(request.form.get("transfer_to") or "").strip().split()
    )[:100]
    if transfer_to:
        owner_conn = _account_connection()
        try:
            active_target = owner_conn.execute(
                f"""SELECT 1 FROM {_account_table('people')}
                    WHERE lower(name)=lower(?) AND active IS TRUE LIMIT 1""",
                (transfer_to,),
            ).fetchone()
        finally:
            owner_conn.close()
        if not active_target:
            return redirect(url_for("admin_page", message="Choose an active owner for the inventory transfer."))
        if not _can_manage_person_name(transfer_to):
            return redirect(url_for("admin_page", message="Choose a collection you manage as the transfer target."))

    if DATABASE_BACKEND == "postgres":
        conn = None
        try:
            from postgres.postgres_app_db import connect_app_database
            from postgres.postgres_people import delete_person as postgres_delete_person

            conn = connect_app_database()
            result = postgres_delete_person(conn, person_id, transfer_to)
            status = result["status"]

            if status == "needs_transfer":
                conn.rollback()
                return redirect(
                    url_for(
                        "admin_page",
                        message=(
                            f"{result['name']} still owns {result['quantity']} card(s). "
                            "Choose another active owner to transfer them to before deleting."
                        ),
                    )
                )
            if status == "invalid_target":
                conn.rollback()
                return redirect(
                    url_for(
                        "admin_page",
                        message="Choose an active owner for the inventory transfer.",
                    )
                )
            if status == "not_found":
                conn.rollback()
                return redirect(
                    url_for("admin_page", message="Person not found.")
                )
            if status == "assigned":
                conn.rollback()
                return redirect(
                    url_for(
                        "admin_page",
                        message=f"{result['name']} is the collection owned by {result['username']}. Delete that account before deleting its collection.",
                    )
                )

            conn.commit()
            message = f"Deleted {result['name']} permanently."
            if result["quantity"] > 0:
                message += (
                    f" Transferred {result['quantity']} card(s) "
                    f"to {result['target_name']}."
                )
            return redirect(url_for("admin_page", message=message))
        except Exception as exc:
            if conn is not None:
                conn.rollback()
            return redirect(
                url_for("admin_page", message=f"Could not delete person: {exc}")
            )
        finally:
            if conn is not None:
                conn.close()

    conn = connect_inventory()
    ensure_people_and_auth(conn)
    try:
        person = conn.execute(
            "SELECT id, name FROM people WHERE id = ?",
            (person_id,),
        ).fetchone()
        if not person:
            return redirect(
                url_for("admin_page", message="Person not found.")
            )

        name = str(person["name"])
        total_qty = int(
            conn.execute(
                """
                SELECT COALESCE(SUM(IFNULL(quantity, 1)), 0)
                FROM inventory
                WHERE owner = ?
                """,
                (name,),
            ).fetchone()[0] or 0
        )
        target_name = None

        if total_qty > 0:
            if not transfer_to or transfer_to.casefold() == name.casefold():
                return redirect(
                    url_for(
                        "admin_page",
                        message=(
                            f"{name} still owns {total_qty} card(s). "
                            "Choose another active owner to transfer them to before deleting."
                        ),
                    )
                )

            target = conn.execute(
                "SELECT name FROM people WHERE name = ? AND active = 1",
                (transfer_to,),
            ).fetchone()
            if not target:
                return redirect(
                    url_for(
                        "admin_page",
                        message="Choose an active owner for the inventory transfer.",
                    )
                )

            target_name = str(target["name"])
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM inventory WHERE owner = ? ORDER BY id",
                (name,),
            ).fetchall()

            for row in rows:
                finish = normalize_finish(row["finish"])
                location = str(row["location"] or "Free")
                deck_id = row["deck_id"]
                scryfall_id = row["scryfall_id"]

                existing = conn.execute(
                    """
                    SELECT id, quantity
                    FROM inventory
                    WHERE owner = ?
                      AND IFNULL(scryfall_id, '') = IFNULL(?, '')
                      AND IFNULL(NULLIF(finish, ''), 'normal') = ?
                      AND COALESCE(location, 'Free') = ?
                      AND IFNULL(deck_id, 0) = IFNULL(?, 0)
                      AND COALESCE(for_vending, 0) = COALESCE(?, 0)
                    ORDER BY id
                    LIMIT 1
                    """,
                    (
                        target_name,
                        scryfall_id,
                        finish,
                        location,
                        deck_id,
                        row["for_vending"],
                    ),
                ).fetchone()

                qty = int(row["quantity"] or 0)
                if existing:
                    conn.execute(
                        "UPDATE inventory SET quantity = quantity + ? WHERE id = ?",
                        (qty, existing["id"]),
                    )
                    conn.execute(
                        "DELETE FROM inventory WHERE id = ?",
                        (row["id"],),
                    )
                else:
                    conn.execute(
                        "UPDATE inventory SET owner = ? WHERE id = ?",
                        (target_name, row["id"]),
                    )
        else:
            conn.execute("BEGIN IMMEDIATE")

        conn.execute("DELETE FROM people WHERE id = ?", (person_id,))
        conn.commit()

        message = f"Deleted {name} permanently."
        if total_qty > 0:
            message += f" Transferred {total_qty} card(s) to {target_name}."
        return redirect(url_for("admin_page", message=message))
    except Exception as exc:
        conn.rollback()
        return redirect(
            url_for(
                "admin_page",
                message=(
                    f"Could not delete "
                    f"{name if 'name' in locals() else 'person'}: {exc}"
                ),
            )
        )
    finally:
        conn.close()


@app.post("/admin/users")
@admin_required
@audited("account_create")
def add_user():
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_user_admin import handle_add_user
        return handle_add_user()

    username = " ".join(str(request.form.get("username") or "").strip().split())[:150]
    password = str(request.form.get("password") or "")
    actor = current_user()
    actor_superadmin = is_superadmin_user(actor)
    role = str(request.form.get("role") or "user").strip().lower()
    manager_username = str(request.form.get("manager_username") or "").strip() if actor_superadmin else str(actor["username"])
    if not actor_superadmin:
        role = "user"
    if role not in {"admin", "user", "vendor"}:
        role = "user"
    if actor_superadmin and role in {"admin", "user"} and not manager_username:
        manager_username = str(actor["username"])
    raw_person_id = str(request.form.get("person_id") or "").strip()
    if not username or len(username) < 2:
        return redirect(url_for("admin_page", message="Username must be at least 2 characters."))
    if len(password) < 12:
        return redirect(url_for("admin_page", message="User password must be at least 12 characters."))
    if role not in {"admin", "user", "vendor"}:
        role = "user"
    conn=connect_inventory(); ensure_people_and_auth(conn)
    if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
        conn.close(); return redirect(url_for("admin_page", message="That username already exists."))
    person_id = None
    if manager_username:
        manager = conn.execute(
            "SELECT username, is_admin, is_superadmin, active FROM users WHERE username=?",
            (manager_username,),
        ).fetchone()
        if not manager or not int(manager["active"]) or not (
            int(manager["is_admin"]) or int(manager["is_superadmin"])
        ):
            conn.close(); return redirect(url_for("admin_page", message="Choose an active administrator as the manager."))
        if role == "admin" and not int(manager["is_superadmin"]):
            conn.close(); return redirect(url_for("admin_page", message="Admin accounts must report directly to a Superadmin."))
        manager_username = str(manager["username"])
    if raw_person_id:
        try:
            person_id = int(raw_person_id)
        except ValueError:
            conn.close(); return redirect(url_for("admin_page", message="Invalid person assignment."))
        person = conn.execute("SELECT id, name, active FROM people WHERE id=?", (person_id,)).fetchone()
        if not person or not int(person["active"]):
            conn.close(); return redirect(url_for("admin_page", message="Choose an active person for this account."))
        # A non-superadmin may use an unassigned collection for a new
        # account. The ownership check below rejects every collection that
        # already belongs to an account, including the actor's own collection.
        assigned = conn.execute(
            "SELECT username FROM users WHERE person_id=? LIMIT 1",
            (person_id,),
        ).fetchone()
        if assigned:
            conn.close(); return redirect(url_for("admin_page", message=f"That collection is already assigned to {assigned['username']}."))
    conn.execute(
        "INSERT INTO users(username,password_hash,is_admin,role,is_superadmin,active,person_id,manager_username) VALUES (?,?,?,?,?,1,?,?)",
        (username,generate_password_hash(password),1 if role=="admin" else 0,role,0,person_id,manager_username),
    )
    linked = conn.execute(
        "SELECT p.name FROM users u JOIN people p ON p.id=u.person_id WHERE u.username=?",
        (username,),
    ).fetchone()
    conn.commit(); conn.close()
    assignment_note = f" and assigned collection {linked['name']}" if linked else ""
    return redirect(url_for("admin_page", message=f"Created {'Admin' if role == 'admin' else 'user'} {username}{assignment_note}."))


@app.post("/admin/users/<username>/person")
@admin_required
@audited("person_assign")
def assign_user_person(username: str):
    """Assign a collection, or create a fresh collection when the selection is empty."""
    if not _can_manage_user_account(username):
        return redirect(url_for("admin_page", message="You can only manage accounts assigned to you."))
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_user_admin import handle_assign_user_person
        return handle_assign_user_person(username)

    username = str(username)[:150]
    raw_person_id = str(request.form.get("person_id") or "").strip()
    person_id: int | None = None
    if raw_person_id:
        try:
            person_id = int(raw_person_id)
        except ValueError:
            return redirect(url_for("admin_page", message="Invalid person assignment."))

    conn = connect_inventory()
    ensure_people_and_auth(conn)
    try:
        user = conn.execute("SELECT username, person_id FROM users WHERE username=?", (username,)).fetchone()
        if not user:
            return redirect(url_for("admin_page", message="Web user not found."))
        if person_id is not None:
            person = conn.execute("SELECT id,name,active FROM people WHERE id=?", (person_id,)).fetchone()
            if not person or not int(person["active"]):
                return redirect(url_for("admin_page", message="Choose an active person."))
            assigned = conn.execute(
                """SELECT username FROM users
                   WHERE person_id=? AND lower(username)<>lower(?) LIMIT 1""",
                (person_id, username),
            ).fetchone()
            if assigned:
                return redirect(url_for(
                    "admin_page",
                    message=f"{person['name']} is already assigned to {assigned['username']}. Choose an unassigned collection instead.",
                ))
        conn.execute("UPDATE users SET person_id=? WHERE username=?", (person_id, username))
        linked = conn.execute(
            "SELECT p.id,p.name FROM users u JOIN people p ON p.id=u.person_id WHERE lower(u.username)=lower(?)",
            (username,),
        ).fetchone()
        conn.commit()
        if linked and person_id is None:
            message = f"Assigned {username} a new collection ({linked['name']})."
        else:
            message = f"Linked {username} to {linked['name']}." if linked else f"Could not resolve a collection for {username}."
        return redirect(url_for("admin_page", message=message))
    except sqlite3.IntegrityError:
        conn.rollback()
        return redirect(url_for("admin_page", message="That collection is already assigned to another account."))
    finally:
        conn.close()




@app.post("/admin/users/<username>/toggle")
@admin_required
@audited("account_toggle")
def toggle_user(username):
    if not _can_manage_user_account(username):
        return redirect(url_for("admin_page", message="You can only manage accounts assigned to you."))
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_user_admin import handle_toggle_user
        return handle_toggle_user(username)

    username = str(username)[:150]
    current = current_user()
    if current and str(current["username"]).casefold() == username.casefold():
        return redirect(url_for("admin_page", message="You cannot deactivate your own account."))
    conn=connect_inventory(); ensure_people_and_auth(conn)
    user=conn.execute("SELECT username,active,is_admin,is_superadmin,role FROM users WHERE username=?",(username,)).fetchone()
    if not user:
        conn.close(); return redirect(url_for("admin_page", message="User not found."))
    if (int(user["is_admin"]) or int(user["is_superadmin"])) and int(user["active"]):
        active_admins=conn.execute("SELECT COUNT(*) FROM users WHERE (is_admin=1 OR is_superadmin=1) AND active=1").fetchone()[0]
        if active_admins <= 1:
            conn.close(); return redirect(url_for("admin_page", message="At least one active administrator must remain."))
    conn.execute("UPDATE users SET active=?, session_version=session_version+1 WHERE username=?", (0 if int(user["active"]) else 1, username))
    conn.commit(); conn.close()
    return redirect(url_for("admin_page", message=f"{'Activated' if not int(user['active']) else 'Deactivated'} {username}."))


@app.post("/admin/users/<username>/password")
@admin_required
@audited("password_reset")
def admin_reset_user_password(username):
    if not _can_manage_user_account(username):
        return redirect(url_for("admin_page", message="You can only manage accounts assigned to you."))
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_user_admin import handle_admin_reset_user_password
        return handle_admin_reset_user_password(username)

    password=str(request.form.get("password") or "")
    if len(password)<12:
        return redirect(url_for("admin_page", message="Password must be at least 12 characters."))
    conn=connect_inventory(); cur=conn.execute("UPDATE users SET password_hash=?, session_version=session_version+1 WHERE username=?", (generate_password_hash(password), str(username)[:150])); conn.commit(); changed=cur.rowcount; conn.close()
    return redirect(url_for("admin_page", message=("Password reset." if changed else "User not found.")))


@app.post("/admin/users/<username>/rename")
@admin_required
@audited("account_rename")
def rename_user(username):
    if not _can_manage_user_account(username):
        return redirect(url_for("admin_page", message="You can only manage accounts assigned to you."))
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_user_admin import handle_rename_user
        return handle_rename_user(username)

    old_username = str(username)[:150]
    new_username = " ".join(str(request.form.get("new_username") or "").strip().split())[:150]
    if len(new_username) < 2:
        return redirect(url_for("admin_page", message="Username must be at least 2 characters."))
    conn=connect_inventory(); ensure_people_and_auth(conn)
    try:
        user = conn.execute("SELECT username FROM users WHERE username=?", (old_username,)).fetchone()
        if not user:
            return redirect(url_for("admin_page", message="User not found."))
        existing = conn.execute("SELECT username FROM users WHERE username=? AND username<>?", (new_username, old_username)).fetchone()
        if existing:
            return redirect(url_for("admin_page", message="That username already exists."))
        logged_in_username = str(session.get("username") or "")
        is_self_rename = bool(logged_in_username) and logged_in_username.casefold() == old_username.casefold()
        conn.execute("UPDATE users SET username=? WHERE username=?", (new_username, old_username))
        conn.commit()
        if is_self_rename:
            session["username"] = new_username
        return redirect(url_for("admin_page", message=f"Renamed {old_username} to {new_username}."))
    except sqlite3.IntegrityError:
        conn.rollback()
        return redirect(url_for("admin_page", message="That username already exists."))
    finally:
        conn.close()


@app.post("/admin/users/<username>/manager")
@superadmin_required
@audited("manager_change")
def change_user_manager(username):
    """Assign or change an existing account's manager (Superadmin only)."""
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_user_admin import handle_change_user_manager
        return handle_change_user_manager(username)

    target_username = str(username)[:150]
    requested_manager = str(request.form.get("manager_username") or "").strip()
    conn = connect_inventory()
    ensure_people_and_auth(conn)
    try:
        user = conn.execute(
            """
            SELECT username, role, is_admin, is_superadmin
            FROM users
            WHERE lower(username)=lower(?)
            """,
            (target_username,),
        ).fetchone()
        if not user:
            return redirect(url_for("admin_page", message="User not found."))
        role = str(user["role"] or "").strip().lower()
        if int(user["is_superadmin"]) or role == "superadmin":
            return redirect(url_for("admin_page", message="Superadmin accounts do not have a manager."))
        manager_username = None
        if requested_manager:
            if requested_manager.casefold() == str(user["username"]).casefold():
                return redirect(url_for("admin_page", message="An account cannot manage itself."))
            manager = conn.execute(
                """
                SELECT username, is_admin, is_superadmin, active
                FROM users
                WHERE lower(username)=lower(?)
                """,
                (requested_manager,),
            ).fetchone()
            if not manager or not int(manager["active"]) or not (
                int(manager["is_admin"]) or int(manager["is_superadmin"])
            ):
                return redirect(url_for("admin_page", message="Choose an active administrator as the manager."))
            if role == "admin" and not int(manager["is_superadmin"]):
                return redirect(url_for("admin_page", message="Admin accounts must report directly to a Superadmin."))
            manager_username = str(manager["username"])
        elif role == "admin":
            return redirect(url_for("admin_page", message="Admin accounts must report directly to a Superadmin."))

        conn.execute(
            "UPDATE users SET manager_username=? WHERE username=?",
            (manager_username, user["username"]),
        )
        conn.commit()
        message = (
            f"Updated manager for {user['username']} to {manager_username}."
            if manager_username
            else f"Removed the manager from {user['username']}."
        )
        return redirect(url_for("admin_page", message=message))
    except sqlite3.IntegrityError:
        conn.rollback()
        return redirect(url_for("admin_page", message="Could not update the account manager."))
    finally:
        conn.close()


@app.post("/admin/users/<username>/role")
@superadmin_required
@audited("role_change")
def change_user_role(username):
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_user_admin import handle_change_user_role
        return handle_change_user_role(username)

    username = str(username)[:150]
    role = str(request.form.get("role") or "vendor").strip().lower()
    if role not in {"admin", "vendor"}:
        role = "vendor"
    conn=connect_inventory(); ensure_people_and_auth(conn)
    try:
        user=conn.execute("SELECT username,is_admin,is_superadmin,active FROM users WHERE username=?",(username,)).fetchone()
        if not user:
            return redirect(url_for("admin_page", message="User not found."))
        if int(user["is_superadmin"]):
            return redirect(url_for("admin_page", message="The superadmin account cannot be changed to a normal role."))
        if int(user["is_admin"]) and role == "vendor":
            active_admins=conn.execute("SELECT COUNT(*) FROM users WHERE (is_admin=1 OR is_superadmin=1) AND active=1").fetchone()[0]
            if active_admins <= 1:
                return redirect(url_for("admin_page", message="At least one active administrator must remain."))
        is_admin = 1 if role == "admin" else 0
        conn.execute("UPDATE users SET role=?, is_admin=?, session_version=session_version+1 WHERE username=?", (role,is_admin,username))
        conn.commit()
        return redirect(url_for("admin_page", message=f"Updated {username} to {role}."))
    finally:
        conn.close()


@app.post("/admin/users/<username>/delete")
@admin_required
@audited("account_delete")
def delete_user(username):
    if not _can_manage_user_account(username):
        return redirect(url_for("admin_page", message="You can only manage accounts assigned to you."))
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_user_admin import handle_delete_user
        return handle_delete_user(username)

    username = str(username)[:150]
    current = current_user()
    if current and str(current["username"]).casefold() == username.casefold():
        return redirect(url_for("admin_page", message="You cannot delete your own account."))
    conn=connect_inventory(); ensure_people_and_auth(conn)
    try:
        user=conn.execute("SELECT username,is_admin,is_superadmin,active FROM users WHERE username=?",(username,)).fetchone()
        if not user:
            return redirect(url_for("admin_page", message="User not found."))
        if int(user["is_superadmin"]):
            active_superadmins=conn.execute("SELECT COUNT(*) FROM users WHERE is_superadmin=1 AND active=1").fetchone()[0]
            if active_superadmins <= 1:
                return redirect(url_for("admin_page", message="You cannot delete the last superadmin account."))
        if int(user["is_admin"]) or int(user["is_superadmin"]):
            active_admins=conn.execute("SELECT COUNT(*) FROM users WHERE (is_admin=1 OR is_superadmin=1) AND active=1").fetchone()[0]
            if int(user["active"]) and active_admins <= 1:
                return redirect(url_for("admin_page", message="You cannot delete the last active administrator."))
        conn.execute("DELETE FROM users WHERE username=?", (username,))
        conn.commit()
        return redirect(url_for("admin_page", message=f"Deleted web user {username} permanently."))
    finally:
        conn.close()


@app.post("/admin/password")
@admin_required
def admin_change_password_legacy():
    """Backward-compatible admin-only URL; the current UI uses Preferences."""
    return change_password()


@app.post("/account/password")
@login_required
@audited("password_change")
def change_password():
    user = current_user()
    if not user:
        return redirect(url_for("login"))
    username = str(user["username"])
    # Guessing the current password from a stolen session is limited the same
    # way as guessing it at the sign-in page.
    allowed, _ = check_login_rate_limits(username)
    if not allowed:
        return redirect(url_for("preferences_page", message="Too many failed attempts. Please wait and try again."))
    if not check_password_hash(user["password_hash"], str(request.form.get("current_password") or "")):
        record_failed_login(username)
        return redirect(url_for("preferences_page", message="The current password was not correct."))

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_user_admin import handle_change_password
        response = handle_change_password()
    else:
        password = str(request.form.get("password") or "")
        if len(password) < 12:
            return redirect(url_for("preferences_page", message="Password must be at least 12 characters."))
        conn = connect_inventory()
        conn.execute(
            "UPDATE users SET password_hash = ?, session_version = session_version + 1 WHERE username = ?",
            (generate_password_hash(password), username),
        )
        conn.commit()
        conn.close()
        response = redirect(url_for("preferences_page", message="Password updated."))
    # Every other device is signed out; this one stays signed in.
    refresh_own_session_version(username)
    return response


@app.post("/account/sessions/revoke")
@login_required
@audited("sessions_revoke")
def account_revoke_sessions():
    """Sign out of every device, including this one."""
    revoke_sessions(str(current_user()["username"]))
    session.clear()
    flash("You have been signed out of all devices. Sign in again to continue.", "error")
    return redirect(url_for("login"))


@app.post("/admin/set_counts")
@admin_required
def set_counts():
    data = request.get_json(silent=True) or {}
    scryfall_id = str(data.get("scryfall_id") or "").strip()
    owner = str(data.get("owner") or "").strip()[:100]
    try:
        normal_qty = max(0, int(data.get("normal", 0)))
        foil_qty = max(0, int(data.get("foil", 0)))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Counts must be whole numbers."}), 400
    if not scryfall_id or not owner:
        return jsonify({"success": False, "error": "scryfall_id and owner are required"}), 400
    if not _can_manage_person_name(owner):
        return jsonify({"success": False, "error": "You can only edit a collection you manage."}), 403

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_inventory_counts import set_inventory_finish_counts

        updated = set_inventory_finish_counts(
            scryfall_id=scryfall_id,
            owner=owner,
            normal_qty=normal_qty,
            foil_qty=foil_qty,
            normalize_finish=normalize_finish,
        )
        if not updated:
            return jsonify({
                "success": False,
                "error": "No inventory row found for this card and owner.",
            }), 404
        return jsonify({"success": True})

    conn = connect_inventory()
    ensure_people_and_auth(conn)
    rows = conn.execute("SELECT id, finish FROM inventory WHERE scryfall_id = ? AND owner = ?", (scryfall_id, owner)).fetchall()
    # Capture metadata before changing or deleting any finish row. If the only
    # existing row is Normal and the requested Normal quantity is zero, querying
    # for a source row inside the later Foil branch would find nothing and silently
    # lose the card. Keep this snapshot so finish changes can safely replace a row.
    source = conn.execute(
        "SELECT name,set_code,rarity,price,collector_number,tcgplayer_id,location,deck_id,for_vending "
        "FROM inventory WHERE scryfall_id = ? AND owner = ? ORDER BY id LIMIT 1",
        (scryfall_id, owner),
    ).fetchone()
    if not source:
        conn.close()
        return jsonify({"success": False, "error": "No inventory row found for this card and owner."}), 404

    # Preserve card metadata from any existing row. Create missing finish rows only if needed.
    try:
        for finish, qty in (("normal", normal_qty), ("foil", foil_qty)):
            row = next((r for r in rows if normalize_finish(r["finish"]) == finish), None)
            if row:
                if qty == 0:
                    conn.execute("DELETE FROM inventory WHERE id = ?", (row["id"],))
                else:
                    conn.execute("UPDATE inventory SET quantity = ? WHERE id = ?", (qty, row["id"]))
            elif qty > 0:
                conn.execute(
                    """INSERT INTO inventory(scryfall_id,name,set_code,rarity,price,owner,quantity,finish,collector_number,tcgplayer_id,location,deck_id,for_vending)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scryfall_id, source["name"], source["set_code"], source["rarity"], source["price"], owner,
                     qty, finish, source["collector_number"], source["tcgplayer_id"], source["location"] or "Free",
                     source["deck_id"], source["for_vending"]),
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return jsonify({"success": True})


@app.route("/")
@admin_required
def index():
    search = request.args.get("q", "").strip()
    owner_explicit = "owner" in request.args
    requested_owner = request.args.get("owner", "").strip()
    user = current_user()
    editable_owners = _accessible_person_names(user)
    include_public_cards = request.args.get("public", "").strip().lower() in {"1", "true", "yes", "on"}
    owner_filter = _effective_inventory_owner(
        user,
        requested_owner,
        owner_explicit=owner_explicit,
        include_public=include_public_cards,
    )
    editable_deck_ids = _editable_deck_ids(user)
    finish_filter = request.args.get("finish", "").strip().lower()
    type_filter = request.args.get("type", "").strip()
    color_filter = request.args.get("color", "").strip().lower()
    public_filters_restricted = include_public_cards
    if include_public_cards:
        # Public mode shares card information, not collection-specific metadata.
        # Ignore search qualifiers that would infer storage/deck/vending details.
        search = re.sub(
            r'(?<!\S)-?(?:loc|location|deck|vending)(?::|=)(?:"(?:\\.|[^"\\])*"|\S+)',
            " ",
            search,
            flags=re.IGNORECASE,
        ).strip()
    location_filter = "" if public_filters_restricted else request.args.get("location", "").strip()
    vending_filter = "" if public_filters_restricted else request.args.get("vending", "").strip().lower()
    if vending_filter not in {"", "yes", "no"}:
        vending_filter = ""
    if finish_filter not in {"", "normal", "foil"}:
        finish_filter = ""
    sort_key = request.args.get("sort", "date")
    direction = request.args.get("dir", "desc")
    _, _, query_order, query_direction = parse_scryfall_search(search)
    if query_order:
        sort_key = query_order
    if query_direction:
        direction = query_direction
    if sort_key not in SORTS:
        sort_key = "date"
    if direction not in {"asc", "desc"}:
        direction = "desc"
    view = request.args.get("view", "grid")
    if view not in {"list", "grid"}:
        view = "list"

    page_size = 100
    try:
        page = max(1, int(request.args.get("page", "1")))
    except (TypeError, ValueError):
        page = 1

    only_owner_scope = (
        bool(owner_filter)
        and not isinstance(owner_filter, (list, tuple, set))
        and not (
            search or finish_filter or type_filter or color_filter or location_filter or vending_filter
        )
    )
    if only_owner_scope:
        # The common default view is a linked person's collection. One grouped
        # full-inventory summary gives both global totals and that person's visible
        # total/row count, avoiding two full summary passes on every page request.
        owner_totals, owner_counts, grand_total, global_finish_totals, _, owner_row_counts = inventory_summary(
            "", "", "", sort_key, direction
        )
        selected_owner_counts = owner_counts.get(owner_filter, {"normal": 0, "foil": 0})
        visible_total = owner_totals.get(owner_filter, 0.0)
        visible_owner_totals = {owner_filter: visible_total}
        visible_owner_counts = {owner_filter: selected_owner_counts}
        visible_finish_totals = dict(selected_owner_counts)
        result_count = owner_row_counts.get(owner_filter, 0)
    else:
        visible_owner_totals, visible_owner_counts, visible_total, visible_finish_totals, result_count, _ = inventory_summary(
            search, owner_filter, finish_filter, sort_key, direction, type_filter, color_filter, location_filter, vending_filter
        )
        if not (search or owner_filter or finish_filter or type_filter or color_filter or location_filter or vending_filter):
            owner_totals, owner_counts, grand_total, global_finish_totals = (
                visible_owner_totals, visible_owner_counts, visible_total, visible_finish_totals
            )
        else:
            owner_totals, owner_counts, grand_total, global_finish_totals, _, _ = inventory_summary("", "", "", "date", "desc")

    page_count = max(1, (result_count + page_size - 1) // page_size)
    page = min(page, page_count)
    inventory, *_ = inventory_rows(
        search, owner_filter, finish_filter, sort_key, direction, type_filter, color_filter, location_filter, vending_filter,
        limit=page_size, offset=(page - 1) * page_size,
    )

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_inventory import fetch_inventory_page_options

        conn = connect_app_database()
        try:
            owners, decks, total_rows, total_cards, locations = (
                fetch_inventory_page_options(conn)
            )
        finally:
            conn.close()
        if not is_superadmin_user(user):
            visible_owners = list(editable_owners)
            if include_public_cards:
                visible_owners.extend(_public_person_names())
            allowed = {name.casefold() for name in visible_owners}
            owners = [name for name in owners if str(name).casefold() in allowed]
    else:
        conn = connect_inventory()
        owners = active_people(conn)
        if not is_superadmin_user(user):
            visible_owners = list(editable_owners)
            if include_public_cards:
                visible_owners.extend(_public_person_names())
            allowed = {name.casefold() for name in visible_owners}
            owners = [name for name in owners if str(name).casefold() in allowed]
        decks = conn.execute("SELECT id, name FROM decklists ORDER BY name COLLATE NOCASE").fetchall()
        total_rows = conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0]
        total_cards = conn.execute("SELECT COALESCE(SUM(IFNULL(quantity,1)),0) FROM inventory").fetchone()[0]
        locations = [r[0] for r in conn.execute("SELECT DISTINCT COALESCE(location, 'Free') FROM inventory ORDER BY COALESCE(location, 'Free') COLLATE NOCASE").fetchall()]
        if "Free" not in locations:
            locations.insert(0, "Free")
        conn.close()

    if not is_superadmin_user(user):
        # Storage locations are private metadata and are never exposed for
        # public-only collections, even when their cards are included.
        readable_owner_names = list(editable_owners)
        if readable_owner_names:
            from_marks = ", ".join("?" for _ in readable_owner_names)
            game_filter = " AND game_id = 'mtg'" if DATABASE_BACKEND == "postgres" else ""
            location_conn = _account_connection()
            try:
                locations = [
                    row["location"]
                    for row in location_conn.execute(
                        f"""
                        SELECT location
                        FROM (
                            SELECT DISTINCT COALESCE(location, 'Free') AS location
                            FROM {_account_table('inventory')}
                            WHERE 1 = 1 {game_filter}
                              AND lower(COALESCE(owner, 'Me')) IN ({from_marks})
                        ) AS visible_locations
                        ORDER BY lower(location), location
                        """,
                        [name.casefold() for name in readable_owner_names],
                    ).fetchall()
                ]
            finally:
                location_conn.close()
        else:
            locations = ["Free"]

    if not is_superadmin_user(user):
        visible_owners = list(editable_owners)
        if include_public_cards:
            visible_owners.extend(_public_person_names())
        allowed = {name.casefold() for name in visible_owners}
        owner_totals = {name: value for name, value in owner_totals.items() if name.casefold() in allowed}
        owner_counts = {name: value for name, value in owner_counts.items() if name.casefold() in allowed}
        grand_total = sum(float(value or 0) for value in owner_totals.values())
        global_finish_totals = {
            finish: sum(int(counts.get(finish, 0) or 0) for counts in owner_counts.values())
            for finish in ("normal", "foil")
        }

    return render_template(
        "index.html",
        inventory=inventory,
        owner_totals=owner_totals,
        owner_counts=owner_counts,
        grand_total=grand_total,
        visible_total=visible_total,
        visible_owner_totals=visible_owner_totals,
        visible_owner_counts=visible_owner_counts,
        global_finish_totals=global_finish_totals,
        visible_finish_totals=visible_finish_totals,
        owners=owners,
        selected_owner=(
            requested_owner
            if owner_explicit and requested_owner
            else owner_filter if isinstance(owner_filter, str) else ""
        ),
        include_public_cards=include_public_cards,
        public_filters_restricted=public_filters_restricted,
        owner_explicit=owner_explicit,
        selected_finish=finish_filter,
        selected_type=type_filter,
        selected_color=color_filter,
        selected_location=location_filter,
        selected_vending=vending_filter,
        locations=locations,
        decks=decks,
        editable_deck_ids=editable_deck_ids,
        search=search,
        sort_key=sort_key,
        direction=direction,
        view=view,
        result_count=result_count,
        page=page,
        page_size=page_size,
        page_count=page_count,
        total_rows=total_rows,
        total_cards=total_cards,
        postgres_mode=(DATABASE_BACKEND == 'postgres'),
        editable_owners=editable_owners,
        admin_user=(current_admin() or (str(user["username"]) if user and str(user["role"]).lower() in {"user", "member"} else None)),
        admin_is_superadmin=is_superadmin_user(user),
    )


@app.post("/update")
@admin_required
def update_inventory():
    data = request.get_json(silent=True) or {}
    try:
        item_id = int(data.get("id"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Invalid id"}), 400
    field = data.get("field")
    value = data.get("value")
    if not _inventory_row_for_write(item_id):
        return jsonify({"success": False, "error": "Inventory row not found."}), 404
    if not _can_manage_inventory_row(item_id):
        return jsonify({"success": False, "error": "You can only edit cards in collections you manage."}), 403
    if field not in {"quantity", "owner", "finish", "rarity", "location", "for_vending", "deck_id"}:
        return jsonify({"success": False, "error": "Invalid field"}), 400
    if field == "quantity":
        value = parse_qty(value)
    elif field == "owner":
        value = str(value or "Me").strip()[:100] or "Me"
        conn_check = _account_connection()
        try:
            active_clause = "active IS TRUE" if DATABASE_BACKEND == "postgres" else "active=1"
            valid = conn_check.execute(
                f"SELECT 1 FROM {_account_table('people')} WHERE lower(name)=lower(?) AND {active_clause} LIMIT 1",
                (value,),
            ).fetchone()
        finally:
            conn_check.close()
        if not valid:
            return jsonify({"success": False, "error": "Owner is not active"}), 400
        if not _can_manage_person_name(value):
            return jsonify({"success": False, "error": "You cannot move cards into a collection you do not manage."}), 403
    elif field == "finish":
        value = normalize_finish(value)
    elif field == "rarity":
        value = str(value or "").strip()[:40] or None
    elif field == "location":
        value = str(value or "Free").strip()[:120] or "Free"
    elif field == "for_vending":
        if value in (True, 1, "1", "true", "yes", "on"):
            value = 1
        elif value in (False, 0, "0", "false", "no", "off"):
            value = 0
        else:
            return jsonify({"success": False, "error": "Vending flag must be on or off."}), 400
    elif field == "deck_id":
        if value in (None, "", "none", "unassigned"):
            value = None
        else:
            try:
                value = int(value)
            except (TypeError, ValueError):
                return jsonify({"success": False, "error": "Invalid deck."}), 400
            if not _can_manage_deck(value):
                deck_conn = _account_connection()
                try:
                    game_filter = " AND game_id='mtg'" if DATABASE_BACKEND == "postgres" else ""
                    deck_exists = deck_conn.execute(
                        f"SELECT 1 FROM {_account_table('decklists')} WHERE id=?{game_filter} LIMIT 1",
                        (value,),
                    ).fetchone()
                finally:
                    deck_conn.close()
                if deck_exists:
                    return jsonify({"success": False, "error": "You cannot assign cards to a deck you do not manage."}), 403

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_inventory_update import update_inventory_field

        result = update_inventory_field(
            item_id=item_id,
            field=field,
            value=value,
            normalize_finish=normalize_finish,
        )

        if result == "updated":
            return jsonify({"success": True})
        if result == "invalid_owner":
            return jsonify({"success": False, "error": "Owner is not active"}), 400
        if result == "deck_not_found":
            return jsonify({"success": False, "error": "Deck not found."}), 404
        if result == "vending_conflict":
            return jsonify({
                "success": False,
                "error": "Cards assigned to a deck cannot be marked for vending. Unassign them first.",
            }), 400
        return jsonify({"success": False, "error": "Row not found"}), 404

    conn = connect_inventory()
    try:
        if field == "owner":
            updated = conn.execute("UPDATE inventory SET owner=? WHERE id=?", (value, item_id)).rowcount
        elif field == "deck_id":
            if value is not None and not conn.execute("SELECT 1 FROM decklists WHERE id=?", (value,)).fetchone():
                return jsonify({"success": False, "error": "Deck not found."}), 404
            if value is None:
                updated = conn.execute("UPDATE inventory SET deck_id=NULL WHERE id=?", (item_id,)).rowcount
            else:
                updated = conn.execute("UPDATE inventory SET deck_id=?, for_vending=0 WHERE id=?", (value, item_id)).rowcount
        elif field == "for_vending":
            row = conn.execute("SELECT deck_id FROM inventory WHERE id=?", (item_id,)).fetchone()
            if not row:
                return jsonify({"success": False, "error": "Row not found"}), 404
            if value and row["deck_id"] is not None:
                return jsonify({"success": False, "error": "Cards assigned to a deck cannot be marked for vending. Unassign them first."}), 400
            updated = conn.execute("UPDATE inventory SET for_vending=? WHERE id=?", (value, item_id)).rowcount
        elif field == "finish":
            # Serialize the read/merge/delete sequence so another edit or scan
            # cannot create a duplicate stack between our lookup and update.
            conn.execute("BEGIN IMMEDIATE")
            source = conn.execute(
                """
                SELECT id, scryfall_id, name, set_code, collector_number, owner,
                       quantity, finish, location, deck_id, for_vending
                FROM inventory
                WHERE id = ?
                """,
                (item_id,),
            ).fetchone()
            if not source:
                updated = 0
            elif normalize_finish(source["finish"]) == value:
                updated = conn.execute(
                    "UPDATE inventory SET finish=? WHERE id=?",
                    (value, item_id),
                ).rowcount
            else:
                source_scryfall_id = str(source["scryfall_id"] or "").strip()
                if source_scryfall_id:
                    printing_match = "scryfall_id = ?"
                    printing_args = [source_scryfall_id]
                else:
                    # Older/manual rows without a Scryfall ID can still merge
                    # when their exact name + set + collector number match.
                    printing_match = """
                        COALESCE(TRIM(scryfall_id), '') = ''
                        AND LOWER(TRIM(name)) = LOWER(TRIM(?))
                        AND LOWER(TRIM(COALESCE(set_code, ''))) = LOWER(TRIM(COALESCE(?, '')))
                        AND LOWER(TRIM(COALESCE(collector_number, ''))) = LOWER(TRIM(COALESCE(?, '')))
                    """
                    printing_args = [
                        source["name"],
                        source["set_code"] or "",
                        source["collector_number"] or "",
                    ]

                matching_rows = conn.execute(
                    f"""
                    SELECT id, quantity
                    FROM inventory
                    WHERE id <> ?
                      AND {printing_match}
                      AND LOWER(TRIM(COALESCE(owner, 'Me'))) = LOWER(TRIM(COALESCE(?, 'Me')))
                      AND LOWER(COALESCE(NULLIF(TRIM(finish), ''), 'normal')) = ?
                      AND LOWER(TRIM(COALESCE(location, 'Free'))) = LOWER(TRIM(COALESCE(?, 'Free')))
                      AND deck_id IS ?
                      AND COALESCE(for_vending, 0) = ?
                    ORDER BY id
                    """,
                    (
                        item_id,
                        *printing_args,
                        source["owner"],
                        value,
                        source["location"],
                        source["deck_id"],
                        int(bool(source["for_vending"])),
                    ),
                ).fetchall()

                if matching_rows:
                    # Keep the oldest matching destination row and fold every
                    # duplicate target row plus the edited row into its quantity.
                    destination_id = int(matching_rows[0]["id"])
                    total_quantity = int(source["quantity"] or 0) + sum(
                        int(match["quantity"] or 0) for match in matching_rows
                    )
                    updated = conn.execute(
                        "UPDATE inventory SET quantity=? WHERE id=?",
                        (total_quantity, destination_id),
                    ).rowcount
                    for duplicate in [item_id, *(int(match["id"]) for match in matching_rows[1:])]:
                        conn.execute("DELETE FROM inventory WHERE id=?", (duplicate,))
                else:
                    updated = conn.execute(
                        "UPDATE inventory SET finish=? WHERE id=?",
                        (value, item_id),
                    ).rowcount
        else:
            updated = conn.execute(f"UPDATE inventory SET {field}=? WHERE id=?", (value, item_id)).rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if not updated:
        return jsonify({"success": False, "error": "Row not found"}), 404
    return jsonify({"success": True})


@app.post("/admin/inventory/bulk-update")
@admin_required
def bulk_update_inventory():
    data = request.get_json(silent=True) or {}

    if DATABASE_BACKEND == "postgres":
        raw_ids = data.get("ids")
        if not isinstance(raw_ids, list):
            return jsonify({"success": False, "error": "Select one or more inventory rows."}), 400
        scoped_ids: list[int] = []
        seen_ids: set[int] = set()
        for raw_id in raw_ids:
            try:
                item_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if item_id > 0 and item_id not in seen_ids:
                seen_ids.add(item_id)
                scoped_ids.append(item_id)
        if not scoped_ids or len(scoped_ids) > 5000:
            return jsonify({"success": False, "error": "Select one or more valid inventory rows (maximum 5,000)."}), 400
        if not _can_manage_inventory_rows(scoped_ids):
            return jsonify({"success": False, "error": "You can only edit cards in collections you manage."}), 403
        owner_supplied = "owner" in data and data.get("owner") not in (None, "", "unchanged")
        owner_value = " ".join(str(data.get("owner") or "").split())[:100] if owner_supplied else None
        if owner_supplied:
            owner_conn = _account_connection()
            try:
                valid_owner = owner_conn.execute(
                    f"""SELECT 1 FROM {_account_table('people')}
                        WHERE lower(name)=lower(?) AND active IS TRUE LIMIT 1""",
                    (owner_value,),
                ).fetchone()
            finally:
                owner_conn.close()
            if not valid_owner:
                return jsonify({"success": False, "error": "Choose an active owner from the people list."}), 400
            if not _can_manage_person_name(owner_value):
                return jsonify({"success": False, "error": "You cannot move cards into a collection you do not manage."}), 403
        raw_deck = data.get("deck_id", "unchanged")
        if "deck_id" in data and raw_deck not in (None, "", "unchanged", "none", "unassigned", "null"):
            try:
                requested_deck_id = int(raw_deck)
            except (TypeError, ValueError):
                return jsonify({"success": False, "error": "Invalid deck selection."}), 400
            deck_conn = _account_connection()
            try:
                valid_deck = deck_conn.execute(
                    f"""SELECT 1 FROM {_account_table('decklists')}
                        WHERE id=? AND game_id='mtg' LIMIT 1""",
                    (requested_deck_id,),
                ).fetchone()
            finally:
                deck_conn.close()
            if not valid_deck:
                return jsonify({"success": False, "error": "Selected deck does not exist."}), 400
            if not _can_manage_deck(requested_deck_id):
                return jsonify({"success": False, "error": "You cannot assign cards to a deck you do not manage."}), 403

        from postgres.postgres_inventory_bulk import apply_bulk_inventory_update

        result = apply_bulk_inventory_update(data)
        if result["status"] == "error":
            return jsonify({
                "success": False,
                "error": result["error"],
            }), int(result["http_status"])

        return jsonify({
            "success": True,
            "updated": int(result["updated"]),
            "selected": int(result["selected"]),
        })
    raw_ids = data.get("ids")
    if not isinstance(raw_ids, list):
        return jsonify({"success": False, "error": "Select one or more inventory rows."}), 400
    ids: list[int] = []
    seen: set[int] = set()
    for raw_id in raw_ids:
        try:
            item_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if item_id > 0 and item_id not in seen:
            seen.add(item_id)
            ids.append(item_id)
    if not ids:
        return jsonify({"success": False, "error": "Select one or more inventory rows."}), 400
    if len(ids) > 5000:
        return jsonify({"success": False, "error": "Select at most 5,000 rows per bulk operation."}), 400
    if not _can_manage_inventory_rows(ids):
        return jsonify({"success": False, "error": "You can only edit cards in collections you manage."}), 403

    assignments: list[str] = []
    values: list[Any] = []
    owner_supplied = "owner" in data and data.get("owner") not in (None, "", "unchanged")
    owner_value = " ".join(str(data.get("owner") or "").split())[:100] if owner_supplied else None
    vending_value = None
    if data.get("for_vending", "unchanged") not in (None, "", "unchanged"):
        raw_vending = data.get("for_vending")
        if raw_vending in (True, 1, "1", "true", "yes", "on"):
            vending_value = 1
        elif raw_vending in (False, 0, "0", "false", "no", "off"):
            vending_value = 0
        else:
            return jsonify({"success": False, "error": "Choose Mark for vending or Remove from vending."}), 400

    location_supplied = "location" in data and data.get("location") not in (None, "")
    location_value = str(data.get("location") or "").strip()[:120] if location_supplied else None
    deck_supplied = "deck_id" in data and data.get("deck_id") not in (None, "", "unchanged")
    deck_value: int | None = None
    if deck_supplied:
        raw_deck = data.get("deck_id")
        if raw_deck not in ("none", "unassigned", "null"):
            try:
                deck_value = int(raw_deck)
            except (TypeError, ValueError):
                return jsonify({"success": False, "error": "Invalid deck selection."}), 400

    if not any((owner_supplied, vending_value is not None, location_supplied, deck_supplied)):
        return jsonify({"success": False, "error": "Choose at least one bulk change."}), 400
    if owner_supplied:
        conn = connect_inventory()
        try:
            valid_owner = conn.execute("SELECT 1 FROM people WHERE name=? COLLATE NOCASE AND active=1", (owner_value,)).fetchone()
        finally:
            conn.close()
        if not valid_owner:
            return jsonify({"success": False, "error": "Choose an active owner from the people list."}), 400
        if not _can_manage_person_name(owner_value):
            return jsonify({"success": False, "error": "You cannot move cards into a collection you do not manage."}), 403
    if deck_supplied and deck_value is not None:
        conn = connect_inventory()
        try:
            valid_deck = conn.execute("SELECT 1 FROM decklists WHERE id=?", (deck_value,)).fetchone()
        finally:
            conn.close()
        if not valid_deck:
            return jsonify({"success": False, "error": "Selected deck does not exist."}), 400
        if not _can_manage_deck(deck_value):
            return jsonify({"success": False, "error": "You cannot assign cards to a deck you do not manage."}), 403
    if deck_supplied and deck_value is not None and vending_value == 1:
        return jsonify({"success": False, "error": "A card cannot be assigned to a deck and marked for vending in the same operation."}), 400

    conn = connect_inventory()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if deck_supplied and deck_value is not None and not conn.execute("SELECT 1 FROM decklists WHERE id=?", (deck_value,)).fetchone():
            conn.rollback()
            return jsonify({"success": False, "error": "Selected deck does not exist."}), 400
        if vending_value == 1 and not (deck_supplied and deck_value is None):
            placeholders = ",".join("?" for _ in ids)
            assigned_count = conn.execute(
                f"SELECT COUNT(*) FROM inventory WHERE id IN ({placeholders}) AND deck_id IS NOT NULL",
                ids,
            ).fetchone()[0]
            if assigned_count:
                conn.rollback()
                return jsonify({"success": False, "error": f"{assigned_count} selected row(s) are assigned to decks. Unassign them before marking them for vending."}), 400
        if owner_supplied:
            assignments.append("owner=?")
            values.append(owner_value)
        if location_supplied:
            assignments.append("location=?")
            values.append(location_value or "Free")
        if deck_supplied:
            assignments.append("deck_id=?")
            values.append(deck_value)
        if deck_supplied and deck_value is not None:
            # Assigning to a deck always removes sale eligibility.
            assignments.append("for_vending=0")
        elif vending_value is not None:
            assignments.append("for_vending=?")
            values.append(vending_value)
        placeholders = ",".join("?" for _ in ids)
        cur = conn.execute(f"UPDATE inventory SET {', '.join(assignments)} WHERE id IN ({placeholders})", values + ids)
        conn.commit()
        updated = cur.rowcount
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return jsonify({"success": True, "updated": updated, "selected": len(ids)})


@app.post("/admin/move_quantity")
@admin_required
def move_quantity():
    data = request.get_json(silent=True) or {}
    try:
        item_id = int(data.get("id"))
        move_qty = int(data.get("quantity"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Invalid item or quantity."}), 400
    destination = " ".join(str(data.get("destination") or "").strip().split())[:120] or "Free"
    if not _inventory_row_for_write(item_id):
        return jsonify({"success": False, "error": "Inventory row not found."}), 404
    if not _can_manage_inventory_row(item_id):
        return jsonify({"success": False, "error": "You can only move cards in collections you manage."}), 403
    if move_qty < 1:
        return jsonify({"success": False, "error": "Quantity must be at least 1."}), 400

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_inventory_move import move_inventory_quantity

        try:
            result, details = move_inventory_quantity(
                item_id=item_id,
                move_qty=move_qty,
                destination=destination,
                normalize_finish=normalize_finish,
            )
        except Exception:
            app.logger.exception("Inventory quantity move failed")
            return jsonify({"success": False, "error": "Could not move the cards. Check the server log."}), 500

        if result == "not_found":
            return jsonify({
                "success": False,
                "error": "Inventory row not found.",
            }), 404

        if result == "quantity_exceeded":
            source_qty, source_location = details
            return jsonify({
                "success": False,
                "error": (
                    f"You only have {source_qty} copy/copies "
                    f"in {source_location}."
                ),
            }), 400

        if result == "same_location":
            return jsonify({
                "success": True,
                "message": "Destination is the current location.",
            })

        return jsonify({
            "success": True,
            "message": f"Moved {move_qty} card(s) to {destination}.",
        })

    conn = connect_inventory()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM inventory WHERE id = ?", (item_id,)).fetchone()
        if not row:
            conn.rollback()
            return jsonify({"success": False, "error": "Inventory row not found."}), 404
        source_qty = int(row["quantity"] or 0)
        source_location = str(row["location"] or "Free")
        if move_qty > source_qty:
            conn.rollback()
            return jsonify({"success": False, "error": f"You only have {source_qty} copy/copies in {source_location}."}), 400
        if destination.casefold() == source_location.casefold():
            conn.rollback()
            return jsonify({"success": True, "message": "Destination is the current location."})

        # Find an existing compatible destination row so split quantities stay tidy.
        target = None
        if row["scryfall_id"]:
            target = conn.execute(
                """SELECT id, quantity FROM inventory
                   WHERE scryfall_id = ? AND owner = ? AND IFNULL(NULLIF(finish,''),'normal') = ?
                     AND COALESCE(location,'Free') = ? AND IFNULL(deck_id,0)=IFNULL(?,0)
                     AND COALESCE(for_vending,0)=COALESCE(?,0) AND id <> ? LIMIT 1""",
                (row["scryfall_id"], row["owner"], normalize_finish(row["finish"]), destination, row["deck_id"], row["for_vending"], item_id),
            ).fetchone()
        else:
            target = conn.execute(
                """SELECT id, quantity FROM inventory
                   WHERE scryfall_id IS NULL AND name = ? COLLATE NOCASE AND set_code = ? COLLATE NOCASE
                     AND COALESCE(collector_number,'') = COALESCE(?, '') AND owner = ?
                     AND IFNULL(NULLIF(finish,''),'normal') = ? AND COALESCE(location,'Free') = ?
                     AND IFNULL(deck_id,0)=IFNULL(?,0) AND COALESCE(for_vending,0)=COALESCE(?,0) AND id <> ? LIMIT 1""",
                (row["name"], row["set_code"], row["collector_number"], row["owner"], normalize_finish(row["finish"]), destination, row["deck_id"], row["for_vending"], item_id),
            ).fetchone()

        if move_qty == source_qty:
            conn.execute("UPDATE inventory SET location = ? WHERE id = ?", (destination, item_id))
        else:
            conn.execute("UPDATE inventory SET quantity = quantity - ? WHERE id = ?", (move_qty, item_id))
            if target:
                conn.execute("UPDATE inventory SET quantity = quantity + ? WHERE id = ?", (move_qty, target["id"]))
            else:
                conn.execute(
                    """INSERT INTO inventory
                       (scryfall_id,name,set_code,rarity,price,owner,quantity,scan_time,finish,collector_number,tcgplayer_id,location,deck_id,for_vending)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (row["scryfall_id"], row["name"], row["set_code"], row["rarity"], row["price"], row["owner"], move_qty,
                     row["scan_time"], normalize_finish(row["finish"]), row["collector_number"], row["tcgplayer_id"], destination, row["deck_id"], row["for_vending"]),
                )
        conn.commit()
        return jsonify({"success": True, "message": f"Moved {move_qty} card(s) to {destination}."})
    except Exception:
        conn.rollback()
        app.logger.exception("Inventory quantity move failed")
        return jsonify({"success": False, "error": "Could not move the cards. Check the server log."}), 500
    finally:
        conn.close()


@app.delete("/delete/<int:item_id>")
@admin_required
def delete_item(item_id: int):
    if not _inventory_row_for_write(item_id):
        return jsonify({"success": False})
    if not _can_manage_inventory_row(item_id):
        return jsonify({"success": False, "error": "You can only delete cards in collections you manage."}), 403
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_inventory_delete import delete_inventory_item

        deleted = delete_inventory_item(item_id=item_id)
        return jsonify({"success": deleted})

    conn = connect_inventory()
    cur = conn.execute("DELETE FROM inventory WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return jsonify({"success": cur.rowcount > 0})


@app.post("/import_csv")
@admin_required
def import_csv():
    if "file" not in request.files:
        return jsonify({"success": False, "error": "No file uploaded"}), 400
    file = request.files["file"]
    filename = file.filename or ""
    if not filename.lower().endswith(".csv"):
        return jsonify({"success": False, "error": "Must be a CSV file"}), 400
    raw = file.stream.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    reader = csv.DictReader(io.StringIO(text, newline=None))
    if not reader.fieldnames:
        return jsonify({"success": False, "error": "CSV has no header row"}), 400

    def get(row: dict[str, Any], *keys: str, default: Any = None) -> Any:
        lowered = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
        for key in keys:
            value = lowered.get(key.lower())
            if value not in (None, ""):
                return value
        return default

    headers = {str(h).strip().lower() for h in reader.fieldnames if h}
    is_manabox = bool(headers & {"manabox id", "binder name", "binder type", "purchase price currency"}) or (
        "set code" in headers and "foil" in headers
    )
    owner_override = str(request.form.get("owner") or "").strip()[:100]
    location_override = str(request.form.get("location") or "").strip()[:120]
    actor = current_user()
    allowed_owners = None
    default_owner = ""
    if actor and not is_superadmin_user(actor):
        allowed_names = _accessible_person_names(actor)
        owner_lookup = {str(name).casefold(): str(name) for name in allowed_names}
        if owner_override and owner_override.casefold() not in owner_lookup:
            return jsonify({"success": False, "error": "You can only import cards into collections assigned to your account."}), 403
        if owner_override:
            owner_override = owner_lookup[owner_override.casefold()]
        else:
            default_owner = owner_lookup.get(str(actor["person_name"] or "").strip().casefold(), "")
        allowed_owners = list(owner_lookup.values())
        if not allowed_owners:
            return jsonify({"success": False, "error": "Your account is not linked to an active collection."}), 403

    def manabox_finish(row: dict[str, Any]) -> str:
        # Keep an explicit Etched label; the boolean column only distinguishes
        # the broader normal-versus-foil family.
        finish_value = get(row, "finish", "printing", "treatment", default="normal")
        normalized_finish = normalize_finish(finish_value)
        if normalized_finish == "etched":
            return "etched"
        # ManaBox's dedicated Foil boolean overrides generic Finish values,
        # including explicit false for ordinary normal/foil rows.
        foil_flag = _import_foil_flag(get(row, "foil", "is foil", "is_foil", "isFoil"))
        if foil_flag is not None:
            return "foil" if foil_flag else "normal"
        return normalized_finish

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_inventory_import import import_inventory_csv

        conn = None
        try:
            conn = connect_app_database()
            result = import_inventory_csv(
                conn,
                reader,
                owner_override=owner_override,
                location_override=location_override,
                allowed_owners=allowed_owners,
                default_owner=default_owner,
                parse_quantity=parse_qty,
                normalize_finish=normalize_finish,
                parse_foil_flag=_import_foil_flag,
            )
            conn.commit()
        except UserInputError as exc:
            if conn is not None:
                conn.rollback()
            return jsonify({"success": False, "error": exc.public_message}), 400
        except Exception:
            if conn is not None:
                conn.rollback()
            app.logger.exception("PostgreSQL CSV import failed")
            return jsonify({
                "success": False,
                "error": "CSV import failed; no rows were imported.",
            }), 500
        finally:
            if conn is not None:
                conn.close()

        if result["unknown_owners"]:
            result["note"] = (
                "Rows for unknown owners were skipped. "
                "Add those people in Admin, then re-import."
            )
        return jsonify({"success": True, **result})

    conn = connect_inventory()
    ensure_people_and_auth(conn)
    known_owner_lookup = {n.casefold(): n for n in active_people(conn)}
    allowed_lookup = (
        {str(name).casefold(): str(name) for name in allowed_owners}
        if allowed_owners is not None else None
    )
    unknown_owners: set[str] = set()
    count = 0
    skipped = 0
    for row in reader:
        name = get(row, "name", "card name")
        if not name:
            skipped += 1
            continue
        scryfall_id = get(row, "scryfall_id", "scryfall id", "uuid", default="")
        set_code = str(get(row, "set_code", "set code", "set", default="")).upper()
        rarity = str(get(row, "rarity", default="Common")).strip()
        if rarity.islower():
            rarity = rarity.title()  # ManaBox uses lowercase (common, mythic...)
        price = get(row, "price", "scanned price", "scanned_price", "purchase price", default="0.00")
        raw_owner = owner_override or str(
            get(row, "owner", default=default_owner or "Me") or default_owner or "Me"
        ).strip()[:100] or default_owner or "Me"
        canonical_owner = known_owner_lookup.get(raw_owner.casefold())
        if canonical_owner is None or (
            allowed_lookup is not None and raw_owner.casefold() not in allowed_lookup
        ):
            unknown_owners.add(raw_owner)
            skipped += 1
            continue
        owner = allowed_lookup.get(raw_owner.casefold(), canonical_owner) if allowed_lookup is not None else canonical_owner
        qty = parse_qty(get(row, "quantity", "qty", default=1))
        finish = manabox_finish(row)
        scan_time = get(row, "scan_date", "scan_time", "scan time", "date", "added", default=datetime.now(timezone.utc).isoformat())
        collector_number = get(row, "collector_number", "collector number", "card number", "number", default="")
        tcgplayer_id = get(row, "tcgplayer_id", "tcgplayer id", "tcgplayer product id", "product id", default="")
        location = location_override or str(get(row, "location", "where", "binder name", default="Free") or "Free").strip()[:120] or "Free"
        raw_vending = get(row, "for_vending", "for vending", "vending")
        if raw_vending is None:
            # Storage location no longer implies sale eligibility. Legacy Free rows
            # are backfilled once by migrate_db(); new imports opt in explicitly.
            for_vending = 0
        else:
            for_vending = int(str(raw_vending).strip().lower() in {"1", "true", "yes", "y", "on", "available"})
        conn.execute(
            """
            INSERT INTO inventory
                (scryfall_id, name, set_code, rarity, price, owner, quantity, scan_time, finish, collector_number, tcgplayer_id, location, for_vending)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (str(scryfall_id), str(name), set_code, str(rarity), str(price), owner, qty, str(scan_time), finish,
             str(collector_number).strip() or None, str(tcgplayer_id).strip() or None, location, for_vending),
        )
        count += 1
    conn.commit()
    conn.close()
    result = {"success": True, "count": count, "skipped": skipped, "format": "manabox" if is_manabox else "standard"}
    if unknown_owners:
        result["unknown_owners"] = sorted(unknown_owners)
        result["note"] = "Rows for unknown owners were skipped. Add those people in Admin, then re-import."
    return jsonify(result)


@app.get("/export_csv")
@admin_required
def export_csv():
    owner = _effective_inventory_owner(current_user(), request.args.get("owner", ""))
    inventory, _, _, _, _, _ = inventory_rows("", owner, "", "date", "desc")
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow([
        "id", "scryfall_id", "name", "set_code", "rarity", "scanned_price", "finish", "quantity", "owner",
        "collector_number", "tcgplayer_id", "location", "for_vending", "current_normal", "current_foil", "current_unit_value",
        "current_total_value", "scan_time",
    ])
    for item in inventory:
        writer.writerow([
            item.get("id"), item.get("scryfall_id"), item.get("name"), item.get("set_code"), item.get("rarity"),
            item.get("scanned_price"), item.get("finish"), item.get("quantity"), item.get("owner"),
            item.get("collector_number"), item.get("tcgplayer_id"), item.get("location"), int(bool(item.get("for_vending"))), item.get("curr_normal"), item.get("curr_foil"),
            item.get("calculated_unit_price"), item.get("calculated_total_value"), item.get("scan_time"),
        ])
    return send_file(
        io.BytesIO(out.getvalue().encode("utf-8")), mimetype="text/csv", as_attachment=True,
        download_name="mtg_inventory_export.csv",
    )


@app.get("/export_manabox_csv")
@admin_required
def export_manabox_csv():
    """Export in ManaBox's collection CSV format (Collection > menu > Import)."""
    owner = _effective_inventory_owner(current_user(), request.args.get("owner", ""))
    inventory, _, _, _, _, _ = inventory_rows("", owner, "", "date", "desc")
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow([
        "Name", "Set code", "Collector number", "Foil", "Rarity", "Quantity", "Scryfall ID",
        "Purchase price", "Purchase price currency", "Condition", "Language", "Misprint", "Altered",
    ])
    for item in inventory:
        writer.writerow([
            item.get("name") or "",
            str(item.get("set_code") or "").lower(),
            item.get("collector_number") or "",
            "normal" if normalize_finish(item.get("finish")) == "normal" else "foil",
            str(item.get("rarity") or "").lower(),
            item.get("quantity") or 1,
            item.get("scryfall_id") or "",
            item.get("scanned_price") or "",
            "USD",
            "near_mint",
            "en",
            "false",
            "false",
        ])
    suffix = f"_{owner.replace(' ', '_')}" if owner else ""
    return send_file(
        io.BytesIO(out.getvalue().encode("utf-8")), mimetype="text/csv", as_attachment=True,
        download_name=f"manabox_export{suffix}.csv",
    )


try:
    _version_info = json.loads((BASE_DIR / "VERSION.json").read_text(encoding="utf-8"))
    APP_VERSION = str(_version_info.get("version") or "unknown")
except (OSError, json.JSONDecodeError, AttributeError):
    APP_VERSION = "unknown"


def _scanner_location_options(conn: sqlite3.Connection, owner: str | None = None) -> list[dict[str, str]]:
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_scanner import fetch_location_options

        return fetch_location_options(conn, owner)

    # Physical locations are plain labels in the current inventory schema (there is
    # no location table/foreign key). Return observed names, with a stable ID equal
    # to the name so clients can carry the choice without guessing numeric IDs.
    if owner:
        rows = conn.execute(
            "SELECT DISTINCT COALESCE(location,'Free') AS name FROM inventory WHERE owner=? ORDER BY name COLLATE NOCASE",
            (owner,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT DISTINCT COALESCE(location,'Free') AS name FROM inventory ORDER BY name COLLATE NOCASE"
        ).fetchall()
    names = [str(row["name"] or "Free") for row in rows]
    if not any(n.casefold() == "free" for n in names):
        names.insert(0, "Free")
    return [{"id": name, "name": name} for name in names]


def _scanner_user_is_admin(user) -> bool:
    return bool(user and (int(user["is_admin"] or 0) or int(user["is_superadmin"] or 0)
                          or str(user["role"] or "").lower() in {"admin", "superadmin"}))


def _scanner_person_options(conn: sqlite3.Connection, people_rows=None) -> list[dict[str, Any]]:
    """Normalize database rows for the session-authorized scanner UI."""
    if people_rows is None:
        people_rows = conn.execute(
            """SELECT p.id, p.name, u.username AS account_id
               FROM people p
               LEFT JOIN users u
                 ON u.active=1 AND u.person_id=p.id
               WHERE p.active=1 ORDER BY p.name COLLATE NOCASE"""
        ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "person_id": int(row["id"]),
            "name": str(row["name"]),
            "account_id": str(row["account_id"]) if row["account_id"] else None,
            "account_name": str(row["account_id"]) if row["account_id"] else None,
        }
        for row in people_rows
    ]


def _scanner_mobile_authorized_people(conn: sqlite3.Connection, user) -> list[dict[str, Any]]:
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_scanner import fetch_mobile_authorized_people

        return fetch_mobile_authorized_people(
            conn, user, is_superadmin=is_superadmin_user(user)
        )

    ensure_people_and_auth(conn)
    if is_superadmin_user(user):
        rows = conn.execute(
            """SELECT p.id,p.name,u.username AS account_id
               FROM people p
               LEFT JOIN users u ON u.active=1 AND u.person_id=p.id
               WHERE p.active=1 ORDER BY p.name COLLATE NOCASE"""
        ).fetchall()
    else:
        managed = _managed_usernames(user)
        if not managed:
            return []
        placeholders = ", ".join("?" for _ in managed)
        rows = conn.execute(
            f"""SELECT p.id,p.name,u.username AS account_id
                FROM people p
                JOIN users u ON u.active=1 AND u.person_id=p.id
                WHERE p.active=1 AND lower(u.username) IN ({placeholders})
                ORDER BY p.name COLLATE NOCASE""",
            [name.casefold() for name in managed],
        ).fetchall()
    return _scanner_person_options(conn, rows)


_DESKTOP_SCANNER_DOWNLOAD_FILES = (
    "README.md",
    "SERVER_INTEGRATION.md",
    "Scanner.py",
    "scanner_engine.py",
    "scanner_requirements.txt",
    "start_scanner.fish",
    "setup_phone_camera.fish",
    "check_ocr_gpu.fish",
    "scanner.env.fish.example",
    "README_GPU.md",
    "camera_probe.py",
    "CHANGES_scanner-client_v39.md",
)


@app.get("/api/scanner/client-data/manifest")
def api_scanner_client_data_manifest():
    """Return metadata for desktop sync using the signed-in account session."""
    auth_failure = _scanner_client_data_auth_failure()
    if auth_failure:
        return auth_failure
    return jsonify(_scanner_client_data_manifest())


@app.get("/api/scanner/client-data/<file_name>")
def api_scanner_client_data_download(file_name: str):
    """Download one allow-listed scanner data file through an account session."""
    auth_failure = _scanner_client_data_auth_failure()
    if auth_failure:
        return auth_failure

    if file_name == "mtg_art_hashes.db":
        try:
            source_path, _info = _scanner_client_art_snapshot()
        except FileNotFoundError:
            app.logger.warning("The art-hash database is unavailable", exc_info=True)
            return jsonify({"success": False, "error": "The art-hash database is unavailable."}), 404
        except Exception:
            app.logger.exception("Could not prepare desktop art-hash download")
            return jsonify({"success": False, "error": "Could not prepare the art-hash database."}), 503
    elif file_name == "tcg_prices.json":
        source_path = PRICES_FILE
        if not source_path.is_file():
            return jsonify({"success": False, "error": "The production TCGCSV price snapshot is unavailable."}), 404
    else:
        return jsonify({"success": False, "error": "Unsupported scanner data file."}), 404

    try:
        sha256 = _scanner_client_file_sha256(source_path)
        response = send_file(
            source_path,
            mimetype="application/octet-stream",
            as_attachment=True,
            download_name=file_name,
            conditional=True,
            max_age=0,
        )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Scanner-File-SHA256"] = sha256
        return response
    except OSError:
        app.logger.exception("Could not stream desktop scanner data file %s", file_name)
        return jsonify({"success": False, "error": "Could not read the scanner data file."}), 503


@app.get("/scanner/desktop/download")
@login_required
def scanner_desktop_download():
    """Download the desktop client source bundle, excluding local secrets and generated data."""
    user = current_user()
    if user and str(user["role"] or "").lower() == "vendor" and not _scanner_user_is_admin(user):
        return render_template("login.html", next_url="", error="This account does not have access to the scanner."), 403

    scanner_dir = BASE_DIR / "scanner-client"
    archive_buffer = io.BytesIO()
    added_files = 0
    with zipfile.ZipFile(archive_buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative_name in _DESKTOP_SCANNER_DOWNLOAD_FILES:
            source_path = scanner_dir / relative_name
            if not source_path.is_file():
                continue
            # Keep paths fixed and predictable; do not include env files, databases,
            # queue files, caches, credentials, test artifacts, or other local files.
            archive.write(source_path, arcname=f"cardscanner-desktop/{relative_name}")
            added_files += 1

    if added_files == 0 or not (scanner_dir / "Scanner.py").is_file():
        app.logger.error("Desktop scanner download bundle is missing required client files")
        return "Desktop scanner bundle is unavailable.", 503

    archive_buffer.seek(0)
    response = send_file(
        archive_buffer,
        mimetype="application/zip",
        as_attachment=True,
        download_name="cardscanner-desktop.zip",
        max_age=0,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.get("/scanner/mobile")
@app.get("/scanner/mobile/")
@login_required
def scanner_mobile_index():
    """Serve the PWA from the same origin and inject this session's CSRF token."""
    user = current_user()
    if user and str(user["role"] or "").lower() == "vendor" and not _scanner_user_is_admin(user):
        return render_template("login.html", next_url="", error="This account does not have access to the scanner."), 403
    index_path = BASE_DIR / "scanner-client" / "mobile-app" / "index.html"
    html = index_path.read_text(encoding="utf-8")
    html = html.replace("__CARD_SCANNER_CSRF_TOKEN__", ensure_csrf_token())
    html = html.replace("__CARD_SCANNER_VERSION__", APP_VERSION)
    response = app.response_class(html, mimetype="text/html")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.get("/scanner/mobile/<path:asset>")
@login_required
def scanner_mobile_asset(asset: str):
    user = current_user()
    if user and str(user["role"] or "").lower() == "vendor" and not _scanner_user_is_admin(user):
        return jsonify({"success": False, "error": "This account does not have access to the scanner."}), 403
    base = BASE_DIR / "scanner-client" / "mobile-app"
    if asset in {"", "index.html"}:
        return scanner_mobile_index()
    return send_from_directory(base, asset)


@app.get("/api/scanner/mobile/options")
@login_required
def api_scanner_mobile_options():
    user = current_user()
    if not user:
        return jsonify({"success": False, "error": "Login required"}), 401
    if str(user["role"] or "").lower() == "vendor" and not _scanner_user_is_admin(user):
        return jsonify({"success": False, "error": "Vendor accounts cannot scan cards."}), 403
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database

        conn = connect_app_database()
    else:
        conn = connect_inventory()
    try:
        if DATABASE_BACKEND != "postgres":
            ensure_people_and_auth(conn)
        people = _scanner_mobile_authorized_people(conn, user)
        if not people and not _scanner_user_is_admin(user):
            return jsonify({"success": False, "error": "This account is not linked to an active person. Ask the CardScanner administrator to map your account to a person."}), 403
        if _scanner_user_is_admin(user):
            locations = _scanner_location_options(conn)
        else:
            owner = people[0]["name"] if people else None
            locations = _scanner_location_options(conn, owner)
        return jsonify({"success": True, "people": people, "locations": locations, "storage_locations": locations,
                        "scanner_vending_default": bool(user["scanner_vending_default"]),
                        "account": {"id": str(user["username"]), "name": str(user["username"])}})
    finally:
        conn.close()


def _scanner_mobile_normalize_collector_number(value: str) -> str:
    """Normalize footer OCR collector numbers like 0175, 175/281, or EOE-175."""
    value = str(value or "").strip().lower().replace(" ", "")
    if "/" in value:
        value = value.split("/", 1)[0]
    value = re.sub(r"^[a-z]{3}-", "", value)
    match = re.fullmatch(r"(\d+)([a-z]?)", value)
    if match:
        digits = match.group(1).lstrip("0")
        if len(digits) <= 4:
            return (digits + match.group(2)) or "0"
    return value


def _scanner_mobile_parse_footer_metadata(metadata_text: str) -> dict[str, str | None]:
    """Parse the *printed metadata rows* on an MTG card footer.

    Do not treat any three-letter token and any nearby digit as a set/collector
    pair. That previously let noisy OCR such as ``REN 1`` override the card title.
    A set code must be in the local catalog and share a footer row with a known
    language marker; the collector number must come from the preceding rarity/
    number row or the same tightly scoped footer line. Unanchored one-digit
    guesses are intentionally rejected.
    """
    result: dict[str, str | None] = {"set_code": None, "collector_number": None}
    raw = str(metadata_text or "")[:500]
    if not raw:
        return result

    global _SCANNER_MOBILE_SET_CODES_CACHE_KEY, _SCANNER_MOBILE_SET_CODES_CACHE
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_scanner import fetch_catalog_set_codes

        conn = connect_app_database()
        try:
            revision, codes = fetch_catalog_set_codes(conn)
        finally:
            conn.close()
        cache_key = ("postgres", revision)
        if cache_key == _SCANNER_MOBILE_SET_CODES_CACHE_KEY and _SCANNER_MOBILE_SET_CODES_CACHE:
            codes = _SCANNER_MOBILE_SET_CODES_CACHE
        else:
            _SCANNER_MOBILE_SET_CODES_CACHE_KEY = cache_key
            _SCANNER_MOBILE_SET_CODES_CACHE = codes
    else:
        if not DB_ART.is_file():
            return result
        try:
            stat = DB_ART.stat()
            cache_key = (str(DB_ART.resolve()), stat.st_mtime_ns, stat.st_size)
            if cache_key == _SCANNER_MOBILE_SET_CODES_CACHE_KEY and _SCANNER_MOBILE_SET_CODES_CACHE:
                codes = _SCANNER_MOBILE_SET_CODES_CACHE
            else:
                con = sqlite3.connect(DB_ART)
                try:
                    codes = {str(row[0] or "").strip().lower() for row in con.execute(
                        "SELECT DISTINCT LOWER(TRIM(set_code)) FROM card_art WHERE COALESCE(set_code,'') <> ''"
                    ).fetchall()}
                finally:
                    con.close()
                _SCANNER_MOBILE_SET_CODES_CACHE_KEY = cache_key
                _SCANNER_MOBILE_SET_CODES_CACHE = codes
        except (sqlite3.Error, OSError):
            return result

    # Current cards print e.g. ``C 0065`` on one row and ``FRA • EN`` below it.
    # Older/bundled OCR engines sometimes flatten the two rows into one string;
    # the same-line path is supported, but still requires a language marker.
    lines = [re.findall(r"[A-Za-z0-9]+(?:[-/][A-Za-z0-9]+)*", line.lower())
             for line in raw.splitlines() if line.strip()]
    if not lines:
        return result
    language_codes = {
        "en", "fr", "de", "es", "it", "pt", "ja", "jp", "ko", "ru",
        "zhs", "zht", "zh", "pl", "cs", "hu", "ar", "he", "la", "grc",
        "sa", "ph", "phy", "qya", "sphy",
    }

    # Find a catalog-known set code on a line that also contains a language
    # marker. Prefer codes immediately to the left of that marker (FRA • EN).
    set_match = None
    for line_index, tokens in enumerate(lines):
        lang_positions = [i for i, token in enumerate(tokens) if token in language_codes]
        if not lang_positions:
            continue
        candidates = []
        for i, token in enumerate(tokens):
            candidate = re.sub(r"[^a-z0-9-]", "", token)
            corrected = candidate.replace("0", "o")
            canonical = candidate if candidate in codes else corrected if corrected in codes else None
            if not canonical or canonical in language_codes or len(canonical) < 3:
                continue
            distance = min(abs(i - j) for j in lang_positions)
            # Set and language are a compact pair in the footer. Avoid codes
            # elsewhere on the line such as an artist or copyright fragment.
            if distance <= 2:
                before_lang = any(i < j for j in lang_positions)
                candidates.append((distance, 0 if before_lang else 1, i, canonical))
        if candidates:
            _, _, token_index, canonical = min(candidates)
            set_match = (line_index, token_index, canonical)
            break
    if not set_match:
        return result

    set_line_index, set_token_index, set_code = set_match

    def number_candidates(tokens: list[str]) -> list[tuple[int, int, str]]:
        found: list[tuple[int, int, str]] = []
        for index, token in enumerate(tokens):
            # Fractions (e.g. 65/290) are strong evidence even if the numerator
            # is one digit. A bare "1" is not strong enough to override the title.
            fraction = re.fullmatch(r"(\d{1,5})/(\d{1,5})", token)
            if fraction:
                found.append((2, index, _scanner_mobile_normalize_collector_number(fraction.group(1))))
                continue
            number = re.fullmatch(r"(\d{2,})([a-z]?)", token)
            if not number:
                continue
            # Drop leading zeros, but keep at least two digits.
            significant = number.group(1).lstrip("0").rjust(2, "0")
            if len(significant) > 5:
                continue
            value = significant + number.group(2)
            digits = re.match(r"\d+", value)
            if digits and len(digits.group(0)) == 4 and 1900 <= int(digits.group(0)) <= 2099:
                continue
            found.append((len(re.sub(r"\D", "", token)), index,
                          _scanner_mobile_normalize_collector_number(token)))
        return found

    number_match = None
    # The collector/rarity line is normally immediately above the set/language
    # line. Prefer it over numbers on the set line or unrelated text.
    for index in range(set_line_index - 1, -1, -1):
        candidates = number_candidates(lines[index])
        if candidates:
            number_match = max(candidates, key=lambda item: (item[0], -item[1]))[2]
            break
    if not number_match:
        candidates = number_candidates(lines[set_line_index])
        # On a flattened row, only accept a number near the selected set code.
        candidates = [item for item in candidates if abs(item[1] - set_token_index) <= 2]
        if candidates:
            number_match = max(candidates, key=lambda item: (item[0], -item[1]))[2]
    if not number_match:
        return result
    result["set_code"] = set_code
    result["collector_number"] = number_match
    return result


def _scanner_mobile_easyocr_footer_text(ocr_rows: Any, image_width: int, image_height: int) -> str:
    """Group EasyOCR word boxes into footer rows, retaining row order and locality."""
    positioned: list[tuple[float, float, str]] = []
    plain: list[str] = []
    for row in ocr_rows or []:
        if isinstance(row, (list, tuple)) and len(row) >= 2 and isinstance(row[1], str):
            bbox = row[0]
            try:
                points = [(float(point[0]), float(point[1])) for point in bbox]
                if len(points) >= 4:
                    center_x = sum(point[0] for point in points) / len(points)
                    center_y = sum(point[1] for point in points) / len(points)
                    # Footer collector data is lower-left. Drop artist/copyright
                    # fragments from the far right of the cropped band.
                    if center_x <= image_width * 0.82:
                        positioned.append((center_y, center_x, str(row[1]).strip()))
                    continue
            except (TypeError, ValueError, IndexError):
                pass
        if isinstance(row, str) and row.strip():
            plain.append(row.strip())
    if not positioned:
        return "\n".join(plain)[:500]

    positioned.sort(key=lambda item: item[0])
    row_tolerance = max(6.0, image_height * 0.08)
    grouped: list[list[tuple[float, float, str]]] = []
    for item in positioned:
        if not grouped or abs(item[0] - sum(x[0] for x in grouped[-1]) / len(grouped[-1])) > row_tolerance:
            grouped.append([item])
        else:
            grouped[-1].append(item)
    text_lines = []
    for group in grouped:
        group.sort(key=lambda item: item[1])
        line = " ".join(item[2] for item in group if item[2])
        if line:
            text_lines.append(re.sub(r"\s+", " ", line).strip())
    return "\n".join(text_lines)[:500]


def _scanner_mobile_cached_card_names() -> list[str]:
    """Distinct local card names for fuzzy OCR correction, cached until DB changes."""
    global _SCANNER_MOBILE_NAMES_CACHE_KEY, _SCANNER_MOBILE_NAMES_CACHE
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_scanner import fetch_catalog_card_names

        conn = connect_app_database()
        try:
            revision, names = fetch_catalog_card_names(conn)
        finally:
            conn.close()
        cache_key = ("postgres", revision)
        if cache_key == _SCANNER_MOBILE_NAMES_CACHE_KEY and _SCANNER_MOBILE_NAMES_CACHE:
            return _SCANNER_MOBILE_NAMES_CACHE
        _SCANNER_MOBILE_NAMES_CACHE_KEY = cache_key
        _SCANNER_MOBILE_NAMES_CACHE = names
        return names

    if not DB_ART.is_file():
        return []
    try:
        stat = DB_ART.stat()
        cache_key = (str(DB_ART.resolve()), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return []
    if cache_key == _SCANNER_MOBILE_NAMES_CACHE_KEY and _SCANNER_MOBILE_NAMES_CACHE:
        return _SCANNER_MOBILE_NAMES_CACHE
    con = sqlite3.connect(DB_ART, timeout=10)
    try:
        rows = con.execute(
            "SELECT DISTINCT TRIM(name) FROM card_art WHERE COALESCE(TRIM(name),'') <> '' ORDER BY name COLLATE NOCASE"
        ).fetchall()
        names = [str(row[0]).strip() for row in rows if str(row[0] or '').strip()]
    finally:
        con.close()
    _SCANNER_MOBILE_NAMES_CACHE_KEY = cache_key
    _SCANNER_MOBILE_NAMES_CACHE = names
    return names


def _scanner_mobile_name_agreement_score(left: str, right: str) -> float:
    """Return conservative whole-name agreement in [0, 1], not partial-word similarity."""
    def normalize(value: str) -> str:
        value = str(value or "").lower().replace("’", "'")
        value = re.sub(r"^[0-9il|]\s+", "", value)
        return re.sub(r"[^a-z0-9]+", " ", value).strip()

    a, b = normalize(left), normalize(right)
    if len(a.replace(" ", "")) < 5 or len(b.replace(" ", "")) < 5:
        return 0.0
    if a == b:
        return 1.0
    sequence = SequenceMatcher(None, a, b, autojunk=False).ratio()
    a_tokens = set(a.split())
    b_tokens = set(b.split())
    token_overlap = len(a_tokens & b_tokens) / max(1, len(a_tokens | b_tokens))
    # Token overlap is deliberately discounted: sharing one generic word cannot
    # validate an otherwise different card title.
    return max(sequence, token_overlap * 0.82)


def _scanner_mobile_title_looks_noisy(ocr_text: str) -> bool:
    """Detect long title-crop transcripts dominated by fragments and unrelated glyphs."""
    raw = re.sub(r"\s+", " ", str(ocr_text or "")).strip()
    if not raw:
        return False
    tokens = re.findall(r"[A-Za-z0-9]+", raw)
    if len(tokens) >= 12 or len(raw) >= 86:
        return True
    short_tokens = sum(len(token) <= 2 for token in tokens)
    longer_tokens = sum(len(token) >= 4 for token in tokens)
    return (len(tokens) >= 7 and short_tokens >= 4 and short_tokens / max(1, len(tokens)) >= 0.35) or (
        len(tokens) >= 8 and longer_tokens <= 2 and short_tokens >= 3
    )


def _scanner_mobile_fuzzy_card_names(ocr_text: str, limit: int = 5) -> list[dict[str, Any]]:
    """Rank noisy OCR as a whole and recover exact card-name fragments cheaply.

    An exact fragment is useful for finding printing candidates, but callers must
    never treat it as independent title proof or use it for one-tap confirmation.
    """
    raw = re.sub(r"\s+", " ", str(ocr_text or "")).strip()[:300]
    if len(raw) < 3:
        return []
    tokens = re.sub(r"[^A-Za-z0-9]+", " ", raw).split()
    compact = re.sub(r"[^A-Za-z0-9]", "", raw)
    if len(compact) < 5 or not any(len(token) >= 3 for token in tokens):
        return []
    names = _scanner_mobile_cached_card_names()
    if not names:
        return []
    limit = max(1, min(int(limit), 8))
    norm = lambda value: re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()

    # On very noisy output, first look for a clean, contiguous card-name fragment.
    # This dictionary pass is linear once and avoids 30k+ fuzzy comparisons per scan.
    fragments: list[str] = []
    exact_fragments: dict[str, dict[str, Any]] = {}
    needs_fragments = len(tokens) > 4 or len(compact) > 28
    if needs_fragments:
        by_normalized_name: dict[str, str] = {}
        for name in names:
            by_normalized_name.setdefault(norm(name), str(name))
        seen: set[str] = {norm(raw)}
        examined = 0
        for window in (1, 2, 3, 4):
            for start_index in range(len(tokens)):
                phrase_tokens = tokens[start_index:start_index + window]
                if len(phrase_tokens) != window:
                    continue
                if window == 1 and len(phrase_tokens[0]) < 6:
                    continue
                if window > 1 and sum(len(token) >= 3 for token in phrase_tokens) < 2:
                    continue
                phrase = " ".join(phrase_tokens)
                normalized_phrase = norm(phrase)
                if len(normalized_phrase.replace(" ", "")) < 5 or normalized_phrase in seen:
                    continue
                seen.add(normalized_phrase)
                fragments.append(phrase)
                exact_name = by_normalized_name.get(normalized_phrase)
                if exact_name:
                    key = exact_name.casefold()
                    candidate = {
                        "name": exact_name, "score": 100, "fragment_match": True,
                        "exact_fragment": True, "fragment_length": len(normalized_phrase),
                    }
                    current = exact_fragments.get(key)
                    if current is None or candidate["fragment_length"] > current["fragment_length"]:
                        exact_fragments[key] = candidate
                examined += 1
                if examined >= 48:
                    break
            if examined >= 48:
                break

    if exact_fragments and _scanner_mobile_title_looks_noisy(raw):
        # The browser/EasyOCR text contains enough unrelated tokens that a fuzzy
        # partial-ratio match against the entire line is not reliable. Return the
        # clean fragment(s) as candidates for manual printing selection instead.
        return sorted(
            exact_fragments.values(),
            key=lambda item: (-int(item["fragment_length"]), item["name"].casefold()),
        )[:limit]

    # Use the fuzzy scorer for the entire crop once. Repeating catalogue-wide fuzzy
    # searches for every fragment made the CPU fallback unnecessarily expensive.
    if process is not None and fuzz is not None:
        whole_choices = process.extract(raw, names, scorer=fuzz.WRatio, limit=max(limit, 8))
    else:
        from difflib import SequenceMatcher
        needle = norm(raw)
        whole_choices = [(name, int(100 * SequenceMatcher(None, needle, norm(name)).ratio()), None)
                         for name in names]
        whole_choices.sort(key=lambda item: item[1], reverse=True)
        whole_choices = whole_choices[:max(limit, 8)]

    ranked_by_name: dict[str, dict[str, Any]] = {}
    for choice in whole_choices:
        name, score = str(choice[0]), int(choice[1])
        ranked_by_name[name.casefold()] = {
            "name": name, "score": score, "fragment_match": False,
            "exact_fragment": False, "fragment_length": 0,
        }
    for key, candidate in exact_fragments.items():
        current = ranked_by_name.get(key)
        if current is None or int(candidate["score"]) > int(current["score"]) or (
            int(candidate["score"]) == int(current["score"]) and int(candidate["fragment_length"]) > int(current.get("fragment_length") or 0)
        ):
            ranked_by_name[key] = candidate

    if not exact_fragments and fragments and process is not None and fuzz is not None:
        # If there was no exact sequence, try only a few longer fragments for OCR
        # typos; never perform dozens of full-catalogue fuzzy scans on one image.
        near_fragments = sorted(set(fragments), key=lambda value: (len(value.split()), len(value)), reverse=True)[:8]
        for phrase in near_fragments:
            choices = process.extract(phrase, names, scorer=fuzz.WRatio, limit=max(limit, 8))
            for choice in choices:
                name, score = str(choice[0]), int(choice[1])
                key = name.casefold()
                candidate = {
                    "name": name, "score": score, "fragment_match": True,
                    "exact_fragment": False, "fragment_length": len(norm(phrase)),
                }
                current = ranked_by_name.get(key)
                if current is None or score > int(current["score"]):
                    ranked_by_name[key] = candidate

    return sorted(
        ranked_by_name.values(),
        key=lambda item: (-int(item.get("score") or 0), -int(item.get("fragment_length") or 0), item["name"].casefold()),
    )[:limit]


def _scanner_mobile_get_easyocr_reader():
    """Create EasyOCR only on first scanner request; default to CPU to protect gaming GPU."""
    global _SCANNER_MOBILE_EASYOCR_READER
    if _SCANNER_MOBILE_EASYOCR_READER is not None:
        return _SCANNER_MOBILE_EASYOCR_READER
    with _SCANNER_MOBILE_EASYOCR_LOCK:
        if _SCANNER_MOBILE_EASYOCR_READER is not None:
            return _SCANNER_MOBILE_EASYOCR_READER
        import easyocr
        use_gpu = os.environ.get("MOBILE_OCR_GPU", "0").strip().lower() in {"1", "true", "yes", "on"}
        _SCANNER_MOBILE_EASYOCR_READER = easyocr.Reader(["en"], gpu=use_gpu)
        return _SCANNER_MOBILE_EASYOCR_READER


_SCANNER_MOBILE_HASH_INDEX_KEY: tuple[Any, ...] | None = None
_SCANNER_MOBILE_HASH_INDEX = None
_SCANNER_MOBILE_HASH_INDEX_LOCK = threading.Lock()


def _scanner_mobile_hash_index():
    """Catalog image hashes held in memory until the catalog changes."""
    global _SCANNER_MOBILE_HASH_INDEX_KEY, _SCANNER_MOBILE_HASH_INDEX
    from scanner_matching import HashIndex

    with _SCANNER_MOBILE_HASH_INDEX_LOCK:
        if DATABASE_BACKEND == "postgres":
            from postgres.postgres_app_db import connect_app_database
            from postgres.postgres_scanner import fetch_catalog_art_hashes, fetch_catalog_revision

            conn = connect_app_database()
            try:
                key = ("postgres", fetch_catalog_revision(conn))
                if key != _SCANNER_MOBILE_HASH_INDEX_KEY or not _SCANNER_MOBILE_HASH_INDEX:
                    _SCANNER_MOBILE_HASH_INDEX = HashIndex(fetch_catalog_art_hashes(conn))
                    _SCANNER_MOBILE_HASH_INDEX_KEY = key
            finally:
                conn.close()
        else:
            if not DB_ART.is_file():
                raise FileNotFoundError(f"Local card catalog is unavailable at {DB_ART}.")
            stat = DB_ART.stat()
            key = (str(DB_ART), stat.st_mtime_ns, stat.st_size)
            if key != _SCANNER_MOBILE_HASH_INDEX_KEY or not _SCANNER_MOBILE_HASH_INDEX:
                catalog = sqlite3.connect(DB_ART, timeout=10)
                try:
                    rows = catalog.execute("SELECT scryfall_id, phash, name FROM card_art").fetchall()
                finally:
                    catalog.close()
                _SCANNER_MOBILE_HASH_INDEX = HashIndex(rows)
                _SCANNER_MOBILE_HASH_INDEX_KEY = key
        return _SCANNER_MOBILE_HASH_INDEX


def _scanner_mobile_catalog_search(name: str, set_code: str = "", collector_number: str = "", limit: int = 40, scryfall_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """Search the local art/catalog database; intentionally never calls Scryfall.

    An empty name is allowed only when both set and collector number are known,
    enabling the footer OCR to recover a printing even when title OCR is poor.
    """
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_scanner import fetch_mobile_catalog_search_results

        conn = connect_app_database()
        try:
            normalized_set = re.sub(
                r"[^a-z0-9-]", "", str(set_code or "").strip().lower()
            )[:12]
            normalized_collector = (
                _scanner_mobile_normalize_collector_number(str(collector_number))
                if collector_number
                else ""
            )
            rows = fetch_mobile_catalog_search_results(
                conn, name, normalized_set, normalized_collector, limit=limit,
                scryfall_ids=scryfall_ids,
            )
        finally:
            conn.close()

        price_snapshot = get_tcg_prices()
        results = []
        for row in rows:
            sid = str(row["scryfall_id"] or "").strip()
            tcg_id = _normalize_tcgplayer_id(row["tcgplayer_id"])
            price = price_snapshot.get(str(tcg_id), {}) if tcg_id else {}
            results.append({
                "id": sid,
                "scryfall_id": sid,
                "name": row["name"],
                "set": row["set_code"],
                "set_code": row["set_code"],
                "rarity": row["rarity"],
                "tcgplayer_id": tcg_id,
                "collector_number": row["collector_number"],
                "set_name": row["set_name"],
                "finishes": row["finishes"],
                "prices": {"usd": price.get("normal"), "usd_foil": price.get("foil")},
                "price_source": (
                    "local_tcgcsv"
                    if price.get("normal") is not None or price.get("foil") is not None
                    else "local_catalog"
                ),
                "image_url": scryfall_image_url(sid),
            })
        return results

    if not DB_ART.is_file():
        raise FileNotFoundError(f"Local card catalog is unavailable at {DB_ART}.")
    name = str(name or "").strip()[:120]
    set_code = re.sub(r"[^a-z0-9-]", "", str(set_code or "").strip().lower())[:12]
    collector_number = str(collector_number or "").strip()[:40]
    normalized_collector = _scanner_mobile_normalize_collector_number(collector_number) if collector_number else ""
    if name and (len(name) < 2 or not any(len(token) >= 2 for token in name.split())):
        return []
    if not name and not (set_code and normalized_collector) and not scryfall_ids:
        return []

    catalog = sqlite3.connect(DB_ART, timeout=10)
    catalog.row_factory = sqlite3.Row
    try:
        columns = {str(row[1]) for row in catalog.execute("PRAGMA table_info(card_art)").fetchall()}
        required = {"scryfall_id", "name", "set_code", "rarity", "tcgplayer_id", "collector_number"}
        if not required.issubset(columns):
            raise RuntimeError("The local card catalog is missing required printing fields. Refresh mtg_art_hashes.db.")
        select = "scryfall_id, name, set_code, rarity, tcgplayer_id, collector_number"
        if "set_name" in columns:
            select += ", set_name"
        if "finishes_json" in columns:
            select += ", finishes_json"
        where: list[str] = []
        args: list[Any] = []
        if scryfall_ids:
            where.append(f"scryfall_id IN ({','.join('?' for _ in scryfall_ids)})")
            args.extend(scryfall_ids)
        if name:
            where.append("name LIKE ? COLLATE NOCASE")
            args.append(_like_pattern(name))
        if set_code:
            where.append("LOWER(TRIM(set_code)) = ?")
            args.append(set_code)
        if collector_number:
            # Footer OCR commonly reads 175 as 0175 or includes 175/281.
            where.append("LOWER(TRIM(COALESCE(collector_number, ''))) IN (?, ?)")
            args.extend([collector_number.lower(), normalized_collector.lower()])
        limit = max(1, min(int(limit), 40))
        if name:
            sql = f"""SELECT {select},
                        CASE WHEN LOWER(TRIM(name))=LOWER(TRIM(?)) THEN 0
                             WHEN name LIKE ? COLLATE NOCASE THEN 1 ELSE 2 END AS match_rank
                     FROM card_art WHERE {' AND '.join(where)}
                     ORDER BY match_rank, name COLLATE NOCASE, set_code COLLATE NOCASE,
                              collector_number COLLATE NOCASE LIMIT ?"""
            args = [name, _prefix_pattern(name), *args, limit]
        else:
            sql = f"""SELECT {select} FROM card_art WHERE {' AND '.join(where)}
                     ORDER BY name COLLATE NOCASE, set_code COLLATE NOCASE,
                              collector_number COLLATE NOCASE LIMIT ?"""
            args.append(limit)
        rows = catalog.execute(sql, args).fetchall()
    except sqlite3.Error as exc:
        raise RuntimeError(f"Local card catalog search failed: {exc}") from exc
    finally:
        catalog.close()

    ids = [str(r["scryfall_id"] or "").strip() for r in rows if r["scryfall_id"]]
    finish_map: dict[str, list[str]] = {}
    if ids:
        inventory = connect_inventory()
        try:
            ensure_card_mapping_table(inventory)
            marks = ",".join("?" for _ in ids)
            for cached in inventory.execute(
                f"SELECT scryfall_id, finishes_json FROM card_price_mapping WHERE scryfall_id IN ({marks})", ids
            ).fetchall():
                try:
                    vals = json.loads(cached["finishes_json"] or "[]")
                    finish_map[str(cached["scryfall_id"])] = [str(v).lower() for v in vals] if isinstance(vals, list) else []
                except (TypeError, json.JSONDecodeError):
                    finish_map[str(cached["scryfall_id"])] = []
        finally:
            inventory.close()
    price_snapshot = get_tcg_prices()
    results = []
    for row in rows:
        sid = str(row["scryfall_id"] or "").strip()
        tcg_id = _normalize_tcgplayer_id(row["tcgplayer_id"])
        price = price_snapshot.get(str(tcg_id), {}) if tcg_id else {}
        results.append({
            "id": sid, "scryfall_id": sid, "name": row["name"],
            "set": str(row["set_code"] or "").lower(), "set_code": str(row["set_code"] or "").lower(),
            "rarity": row["rarity"], "tcgplayer_id": tcg_id,
            "collector_number": row["collector_number"],
            "set_name": row["set_name"] if "set_name" in row.keys() else None,
            "finishes": finish_map.get(sid, []),
            "prices": {"usd": price.get("normal"), "usd_foil": price.get("foil")},
            "price_source": "local_tcgcsv" if price.get("normal") is not None or price.get("foil") is not None else "local_catalog",
            "image_url": scryfall_image_url(sid),
        })
    return results


@app.post("/api/scanner/mobile/recognize")
@login_required
def api_scanner_mobile_recognize():
    """Local OCR: use footer metadata as a clue, but corroborate it against the title."""
    started = time.perf_counter()
    user = current_user()
    if not user or (str(user["role"] or "").lower() == "vendor" and not _scanner_user_is_admin(user)):
        return jsonify({"success": False, "error": "Scanner access denied."}), 403
    upload = request.files.get("card_image")
    if not upload:
        return jsonify({"success": False, "error": "Upload the captured card image."}), 400
    raw = upload.stream.read(8 * 1024 * 1024 + 1)
    if not raw or len(raw) > 8 * 1024 * 1024:
        return jsonify({"success": False, "error": "Card image must be between 1 byte and 8 MB."}), 413
    try:
        import cv2
        import numpy as np
        encoded = np.frombuffer(raw, dtype=np.uint8)
        bgr = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
        if bgr is None or bgr.ndim != 3 or bgr.shape[0] < 200 or bgr.shape[1] < 120:
            return jsonify({"success": False, "error": "Could not decode a full card image. Capture the card again."}), 400
        height, width = bgr.shape[:2]
        reader = _scanner_mobile_get_easyocr_reader()

        # PASS 1 (priority): isolate the lower-left collector-information rows.
        # Older code OCRed the entire bottom 14% of the card, including rules text,
        # set-symbol noise, artist credit and copyright numbers. That caused false
        # pairs such as REN #1. Modern cards put rarity+collector above SET • LANG.
        footer_text = ""
        bottom = bgr[int(height * .895):int(height * .997), int(width * .015):int(width * .72)]
        if bottom.size:
            factor = min(4.0, max(2.2, 1500.0 / max(1, bottom.shape[1])))
            bottom = cv2.resize(bottom, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC)
            bottom_gray = cv2.cvtColor(bottom, cv2.COLOR_BGR2GRAY)
            bottom_gray = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(bottom_gray)
            footer_rows = reader.readtext(bottom_gray, detail=1, paragraph=False)
            footer_text = _scanner_mobile_easyocr_footer_text(footer_rows, bottom_gray.shape[1], bottom_gray.shape[0])
        detected = _scanner_mobile_parse_footer_metadata(footer_text)
        metadata_results = []
        if detected.get("set_code") and detected.get("collector_number"):
            try:
                metadata_results = _scanner_mobile_catalog_search(
                    "", str(detected["set_code"]), str(detected["collector_number"]), limit=8
                )
            except (FileNotFoundError, RuntimeError) as exc:
                app.logger.debug("Mobile metadata-first local lookup unavailable: %s", exc)
                metadata_results = []
        names = list(dict.fromkeys(str(row.get("name") or "") for row in metadata_results if row.get("name")))

        # PASS 2 is required even when the footer appears to identify one printing.
        # OCR can confidently misread a collector digit or set code; the visible card
        # title is an independent sanity check before we call that printing a match.
        title_crop = bgr[int(height * .01):int(height * .17), int(width * .01):int(width * .99)]
        if title_crop.size == 0:
            return jsonify({"success": False, "error": "Card title area is too small."}), 400
        scale = min(3.2, max(1.8, 1150.0 / max(1, title_crop.shape[1])))
        enlarged = cv2.resize(title_crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        gray = cv2.cvtColor(enlarged, cv2.COLOR_BGR2GRAY)
        normalized = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
        text_parts = reader.readtext(normalized, detail=0, paragraph=False)
        raw_title = re.sub(r"\s+", " ", " ".join(str(v) for v in text_parts if str(v).strip())).strip()
        ranked = _scanner_mobile_fuzzy_card_names(raw_title, limit=5) if raw_title else []
        top = ranked[0] if ranked else {"name": None, "score": 0}
        title_score = int(top.get("score") or 0)
        # A clean full-crop match is stronger evidence than finding a name-shaped
        # fragment among unrelated OCR noise. Exact fragment matches can help the
        # client search the catalog, but never independently verify a printing.
        title_name = top.get("name") if (
            title_score >= 70 and not top.get("fragment_match") and not _scanner_mobile_title_looks_noisy(raw_title)
        ) else None
        fragment_candidate = next((candidate for candidate in ranked
                                   if candidate.get("fragment_match") and candidate.get("exact_fragment")
                                   and int(candidate.get("score") or 0) >= 95), None)
        metadata_name = names[0] if len(metadata_results) == 1 and len(names) == 1 else None
        agreement = _scanner_mobile_name_agreement_score(raw_title, metadata_name or "") if metadata_name and raw_title else 0.0
        metadata_verified = bool(metadata_name and title_name and agreement >= 0.62)
        metadata_conflict = bool(
            metadata_name and title_name and title_score >= 72 and agreement < 0.48
        )
        if metadata_verified:
            best_name = metadata_name
            best_score = max(title_score, 96)
            recognition_mode = "metadata_title_verified"
        else:
            best_name = title_name
            best_score = title_score
            recognition_mode = "metadata_title_conflict" if metadata_conflict else "metadata_then_title"
        return jsonify({
            "success": True, "engine": "local_easyocr", "network_lookup": False,
            "recognition_mode": recognition_mode, "ocr_passes": 2,
            "processing_ms": int((time.perf_counter() - started) * 1000),
            "raw_title": raw_title, "matched_name": best_name,
            "match_score": best_score,
            "fragment_suggestion": fragment_candidate.get("name") if fragment_candidate else None,
            "fragment_score": int(fragment_candidate.get("score") or 0) if fragment_candidate else 0,
            "suggestions": ranked[:5],
            "metadata_text": footer_text,
            "detected_set_code": detected.get("set_code") if metadata_verified else None,
            "detected_collector_number": detected.get("collector_number") if metadata_verified else None,
            "metadata_verified": metadata_verified,
            "metadata_conflict": metadata_conflict,
            "metadata_title_agreement": round(agreement, 3),
            "metadata_results": metadata_results,
        })
    except ImportError:
        app.logger.exception("Local EasyOCR dependencies unavailable")
        return jsonify({"success": False, "error": "Local OCR dependencies are unavailable. Browser OCR remains available."}), 503
    except Exception:
        app.logger.exception("Mobile local EasyOCR failed")
        return jsonify({"success": False, "error": "Local OCR failed. Check the server log."}), 500


@app.post("/api/scanner/mobile/match-image")
@login_required
def api_scanner_mobile_match_image():
    """Rank local printings by how closely their artwork matches the photo."""
    started = time.perf_counter()
    user = current_user()
    if not user or (str(user["role"] or "").lower() == "vendor" and not _scanner_user_is_admin(user)):
        return jsonify({"success": False, "error": "Scanner access denied."}), 403
    upload = request.files.get("card_image")
    if not upload:
        return jsonify({"success": False, "error": "Upload the captured card image."}), 400
    raw = upload.stream.read(8 * 1024 * 1024 + 1)
    if not raw or len(raw) > 8 * 1024 * 1024:
        return jsonify({"success": False, "error": "Card image must be between 1 byte and 8 MB."}), 413
    name = str(request.form.get("name") or "").strip()[:120]
    try:
        import cv2
        import numpy as np
        from scanner_matching import choose_matches, photo_hashes

        bgr = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
        if bgr is None or bgr.shape[0] < 200 or bgr.shape[1] < 120:
            return jsonify({"success": False, "error": "Could not decode a full card image. Capture the card again."}), 400
        index = _scanner_mobile_hash_index()
        if name and not index.printings_named(name):
            ranked = _scanner_mobile_fuzzy_card_names(name, limit=1)
            if ranked and int(ranked[0].get("score") or 0) >= 85 and not ranked[0].get("fragment_match"):
                name = str(ranked[0]["name"])
        mode, confident, matches = choose_matches(index, index.distances(photo_hashes(bgr)), name)
        results = []
        if matches:
            ids = [scryfall_id for scryfall_id, _ in matches]
            found = {row["scryfall_id"]: row for row in _scanner_mobile_catalog_search("", limit=40, scryfall_ids=ids)}
            results = [{**found[sid], "image_distance": distance} for sid, distance in matches if sid in found]
    except ImportError:
        app.logger.exception("Image matching dependencies unavailable")
        return jsonify({"success": False, "error": "Image matching is unavailable on this server."}), 503
    except FileNotFoundError:
        app.logger.warning("Mobile local card catalog is unavailable", exc_info=True)
        return jsonify({"success": False, "error": "The local card catalog is unavailable."}), 503
    except Exception:
        app.logger.exception("Mobile image matching failed")
        return jsonify({"success": False, "error": "Image matching failed. Check the server log."}), 500
    return jsonify({
        "success": True, "network_lookup": False, "mode": mode if results else "none",
        "confident": bool(results) and confident, "results": results,
        "processing_ms": int((time.perf_counter() - started) * 1000),
    })


@app.get("/api/scanner/mobile/search")
@login_required
def api_scanner_mobile_search():
    """Authenticated local card-printing search for mobile scanning; no outbound API calls."""
    user = current_user()
    if not user or (str(user["role"] or "").lower() == "vendor" and not _scanner_user_is_admin(user)):
        return jsonify({"success": False, "error": "Scanner access denied."}), 403
    name = str(request.args.get("name") or "").strip()[:120]
    explicit_set = str(request.args.get("set_code") or "").strip()[:12]
    explicit_collector = str(request.args.get("collector_number") or "").strip()[:40]
    metadata_text = str(request.args.get("metadata_text") or "").strip()[:500]
    detected = _scanner_mobile_parse_footer_metadata(metadata_text)
    set_code = explicit_set or str(detected.get("set_code") or "")
    collector_number = explicit_collector or str(detected.get("collector_number") or "")
    # Metadata-first scanning may leave the name blank intentionally. Only permit
    # this when both exact printing identifiers were recovered from the footer.
    metadata_only_query = bool(set_code and collector_number and not name)
    if len(name) < 2 and not metadata_only_query:
        return jsonify({"success": False, "error": "Enter at least two characters of the card name, or provide both set code and collector number."}), 400
    # OCR can prefix a clear title with a stray glyph (e.g. "8 Dedicated Commons").
    # Keep the original if it matches a real card; only retry after zero local matches.
    search_name = name
    try:
        results = _scanner_mobile_catalog_search(search_name, set_code, collector_number, limit=40)
        if not search_name and results:
            distinct_names = list(dict.fromkeys(str(row.get("name") or "") for row in results if row.get("name")))
            if len(distinct_names) == 1:
                search_name = distinct_names[0]
        if not results and re.match(r"^[0-9Il|]\s+(?=[A-Za-z])", search_name):
            corrected = re.sub(r"^[0-9Il|]\s+", "", search_name, count=1).strip()
            if len(corrected) >= 2:
                corrected_results = _scanner_mobile_catalog_search(corrected, set_code, collector_number, limit=40)
                if corrected_results:
                    search_name, results = corrected, corrected_results
                else:
                    unfiltered = _scanner_mobile_catalog_search(corrected, "", "", limit=40)
                    if unfiltered:
                        search_name, results = corrected, unfiltered
        # Desktop scanner behavior: compare otherwise-unmatched OCR text against the
        # full local card-name vocabulary using WRatio. Only accept a strong match.
        if not results:
            # Never fuzzy-match snippets with too little information; partial-match
            # scorers can otherwise turn two or three characters into a wrong card.
            compact_signal = re.sub(r"[^A-Za-z0-9]", "", search_name)
            signal_tokens = re.sub(r"[^A-Za-z0-9]+", " ", search_name).split()
            ranked_names = _scanner_mobile_fuzzy_card_names(search_name, limit=5) if len(compact_signal) >= 5 and any(len(t) >= 3 for t in signal_tokens) else []
            if ranked_names and int(ranked_names[0].get("score") or 0) >= 74:
                best_score = int(ranked_names[0]["score"])
                for candidate in ranked_names:
                    if int(candidate.get("score") or 0) < max(70, best_score - 7):
                        continue
                    candidate_results = _scanner_mobile_catalog_search(str(candidate["name"]), set_code, collector_number, limit=40)
                    if candidate_results:
                        search_name, results = str(candidate["name"]), candidate_results
                        break
        # Exact set+collector is strong local evidence and may recover a name when
        # browser OCR returns nonsense. Results are shown for confirmation, never auto-saved.
        if not results and set_code and collector_number and not name:
            # Metadata-only recovery is allowed only when the client explicitly says
            # title OCR was unusable. Do not override a different recognized title.
            metadata_only = _scanner_mobile_catalog_search("", set_code, collector_number, limit=40)
            if metadata_only:
                results = metadata_only
                distinct_names = list(dict.fromkeys(str(row.get("name") or "") for row in results if row.get("name")))
                if len(distinct_names) == 1:
                    search_name = distinct_names[0]
        if not results and (set_code or collector_number):
            results = _scanner_mobile_catalog_search(search_name, "", "", limit=40)
    except FileNotFoundError:
        app.logger.warning("Mobile local card catalog is unavailable", exc_info=True)
        return jsonify({"success": False, "error": "The local card catalog is unavailable. Mobile search will not fall back to Scryfall; restore or refresh the local card catalog."}), 503
    except RuntimeError:
        app.logger.exception("Mobile local catalog search failed")
        return jsonify({"success": False, "error": "Local card catalog search failed. Refresh the local card catalog or check the server log."}), 500
    metadata_confirmed = bool(
        set_code and collector_number and any(
            str(row.get("set_code") or row.get("set") or "").strip().lower() == set_code.lower()
            and _scanner_mobile_normalize_collector_number(str(row.get("collector_number") or ""))
                == _scanner_mobile_normalize_collector_number(collector_number)
            for row in results
        )
    )
    return jsonify({
        "success": True, "source": "local_catalog", "network_lookup": False, "results": results,
        # Never fill the UI's set filter with an OCR guess unless a matching local
        # printing corroborates the set+number pair.
        "detected_set_code": (detected.get("set_code") or set_code) if metadata_confirmed else None,
        "detected_collector_number": (detected.get("collector_number") or collector_number or None) if metadata_confirmed else None,
        "matched_name": search_name if search_name != name else None,
        "ocr_name_corrected": search_name != name,
        "recognition_mode": "metadata_first" if metadata_only_query else "local_catalog_search",
    })


@app.get("/api/scanner/mobile/price/<scryfall_id>")
@login_required
def api_scanner_mobile_price(scryfall_id: str):
    user = current_user()
    if not user or (str(user["role"] or "").lower() == "vendor" and not _scanner_user_is_admin(user)):
        return jsonify({"success": False, "error": "Scanner access denied."}), 403
    # Mobile scanning uses only local catalog and TCGCSV snapshot data. Do not call
    # resolve_scryfall_mapping() here: that helper can make a live Scryfall request
    # when a mapping is missing, which would create network traffic while scanning.
    sid = str(scryfall_id or "").strip()
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_scanner import resolve_printing_price_mapping

        conn = connect_app_database()
        try:
            mapping = resolve_printing_price_mapping(conn, sid)
            tcg_id = _normalize_tcgplayer_id(mapping.get("tcgplayer_id"))
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        try:
            ensure_card_mapping_table(conn)
            cached = conn.execute(
                "SELECT tcgplayer_id FROM card_price_mapping WHERE scryfall_id=?", (sid,)
            ).fetchone()
            tcg_id = _normalize_tcgplayer_id(cached[0]) if cached else None
        finally:
            conn.close()
        if not tcg_id:
            tcg_id = _art_db_tcgplayer_id(sid)
    prices = get_tcg_prices().get(str(tcg_id), {"normal": None, "foil": None}) if tcg_id else {"normal": None, "foil": None}
    return jsonify({"success": True, "scryfall_id": sid, "tcgplayer_id": tcg_id,
                    "normal": prices.get("normal"), "foil": prices.get("foil"),
                    "source": "local_tcgcsv_snapshot",
                    "source_updated": get_price_meta().get("source_updated"),
                    "snapshot_exists": PRICES_FILE.exists()})


@app.post("/api/scanner/mobile/scan")
@login_required
def api_scanner_mobile_scan():
    user = current_user()
    if not user:
        return jsonify({"success": False, "error": "Login required"}), 401
    if str(user["role"] or "").lower() == "vendor" and not _scanner_user_is_admin(user):
        return jsonify({"success": False, "error": "Vendor accounts cannot scan cards."}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"success": False, "error": "Expected a JSON scan payload."}), 400
    try:
        person_id = int(payload.get("person_id"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Select a person/collection before saving."}), 400

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database

        conn = connect_app_database()
    else:
        conn = connect_inventory()
        ensure_people_and_auth(conn)
    try:
        people = _scanner_mobile_authorized_people(conn, user)
        selected = next((p for p in people if int(p["id"]) == person_id), None)
        if selected is None:
            return jsonify({"success": False, "error": "You are not authorized to scan into that person's collection."}), 403
        expected_account_id = str(selected.get("account_id") or "")
        supplied_account_id = str(payload.get("account_id") or "").strip()
        if supplied_account_id != expected_account_id:
            return jsonify({"success": False, "error": "The selected account/person mapping has changed. Reload scanner options and try again."}), 400
        safe_payload = dict(payload)
        # Never trust the submitted owner label: derive it from the authorized DB row.
        safe_payload["owner"] = selected["name"]
        safe_payload["person_id"] = selected["id"]
        safe_payload["account_id"] = expected_account_id
        # Namespace mobile idempotency keys by authenticated user/person so a
        # client cannot collide with another user's scan-log entry.
        original_scan_id = str(safe_payload.get("scan_id") or "").strip()
        if original_scan_id:
            scoped_id = f"{user['username']}\0{person_id}\0{original_scan_id}".encode("utf-8")
            safe_payload["scan_id"] = hashlib.sha256(scoped_id).hexdigest()
        result = insert_or_increment_scan(safe_payload)
        return jsonify(result)
    except UserInputError as exc:
        return jsonify({"success": False, "error": exc.public_message}), 400
    except Exception:
        app.logger.exception("Authenticated mobile scan failed")
        return jsonify({"success": False, "error": "Server error while saving scan."}), 500
    finally:
        conn.close()


@app.get("/api/health")
def api_health():
    return jsonify({
        "success": True,
        "service": "mtg-scanner-inventory",
        "version": APP_VERSION,
        "card_price_endpoint": True,
    })


@app.get("/api/version")
def api_version():
    return jsonify({"success": True, "version": APP_VERSION, "card_price_endpoint": True})


@app.get("/api/price-history/<tcg_id>")
@vendor_or_admin_required
def api_price_history(tcg_id: str):
    tcg_id = str(tcg_id).strip()
    if not tcg_id:
        return jsonify({"success": False, "error": "Missing TCGplayer ID"}), 400
    try:
        days = int(request.args.get("days", PRICE_HISTORY_DAYS))
    except (TypeError, ValueError):
        days = 90
    days = max(3, min(days, PRICE_HISTORY_DAYS))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_price_history import fetch_price_history, has_owned_product

        conn = connect_app_database()
        try:
            user = current_user()
            is_vendor_only = bool(
                user
                and not int(user["is_admin"])
                and str(user["role"]).lower() == "vendor"
            )
            if is_vendor_only and not has_owned_product(conn, tcg_id, vending_only=True):
                return jsonify({
                    "success": False,
                    "error": "Price history is not available for this product",
                }), 404
            series = fetch_price_history(conn, tcg_id, days)
        finally:
            conn.close()
        if not series:
            return jsonify({
                "success": False,
                "error": "No saved price history is available for this product yet",
            }), 404
        response = jsonify({
            "success": True,
            "tcgplayer_id": tcg_id,
            "days": days,
            "timezone": DISPLAY_TIMEZONE,
            "series": series,
        })
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Vary"] = "Cookie"
        return response

    conn = connect_inventory()
    join_sql = attach_art_join(conn)
    user = current_user()
    is_vendor_only = bool(
        user
        and not int(user["is_admin"])
        and str(user["role"]).lower() == "vendor"
    )
    # Vendors can inspect history only for inventory rows explicitly offered
    # for vending. Administrators and collection users may inspect any product
    # with saved history, including products used only by a decklist.
    if is_vendor_only:
        vending_owned = conn.execute(
            f"""SELECT COUNT(*) FROM inventory i
                {join_sql}
                WHERE COALESCE(
                    NULLIF(TRIM(i.tcgplayer_id), ''),
                    NULLIF(TRIM(a.tcgplayer_id), ''),
                    NULLIF(TRIM(m.tcgplayer_id), '')
                ) = ? AND COALESCE(i.for_vending, 0) = 1""",
            (tcg_id,),
        ).fetchone()[0]
        if not vending_owned:
            conn.close()
            return jsonify({
                "success": False,
                "error": "Price history is not available for this product",
            }), 404
    rows = conn.execute(
        """SELECT captured_at, normal_price, foil_price, source_updated
           FROM price_history
           WHERE tcgplayer_id = ? AND captured_at >= ?
           ORDER BY captured_at ASC""",
        (tcg_id, since),
    ).fetchall()
    conn.close()
    if not rows:
        return jsonify({
            "success": False,
            "error": "No saved price history is available for this product yet",
        }), 404
    normal_points = [
        {
            "captured_at": r["captured_at"],
            "source_updated": r["source_updated"],
            "available": r["normal_price"] is not None,
            "market": r["normal_price"],
            "low": None,
            "mid": None,
            "high": None,
            "direct_low": None,
        }
        for r in rows
    ]
    foil_points = [
        {
            "captured_at": r["captured_at"],
            "source_updated": r["source_updated"],
            "available": r["foil_price"] is not None,
            "market": r["foil_price"],
            "low": None,
            "mid": None,
            "high": None,
            "direct_low": None,
        }
        for r in rows
    ]
    series = []
    if any(point["available"] for point in normal_points):
        series.append({"subtype_name": "Normal", "points": normal_points})
    if any(point["available"] for point in foil_points):
        series.append({"subtype_name": "Foil", "points": foil_points})
    response = jsonify({
        "success": True,
        "tcgplayer_id": tcg_id,
        "days": days,
        "timezone": DISPLAY_TIMEZONE,
        "series": series,
    })
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Cookie"
    return response


def send_discord_message(payload: dict[str, Any]) -> tuple[bool, str]:
    """Post one JSON message to the configured Discord webhook."""
    webhook_url = DISCORD_WEBHOOK_URL
    if not webhook_url:
        return False, "DISCORD_WEBHOOK_URL is not configured."

    try:
        response = requests.post(
            webhook_url,
            json=payload,
            headers={"User-Agent": "CardScanner/1.0"},
            timeout=10,
        )
        response.raise_for_status()
        return True, ""
    except requests.RequestException as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        if status_code is not None:
            return False, f"Discord webhook returned HTTP {int(status_code)}."
        return False, "Could not reach the Discord webhook."


@app.post("/admin/test_discord")
@admin_required
def test_discord():
    ok, msg = send_discord_message({
        "embeds": [{
            "title": "MTG Scanner Inventory — Discord test",
            "description": "Your Discord webhook is working.",
            "fields": [
                {"name": "Price history", "value": f"{PRICE_HISTORY_DAYS} days retained", "inline": True},
                {"name": "Display timezone", "value": DISPLAY_TIMEZONE, "inline": True},
            ],
            "footer": {"text": "MTG Scanner Inventory"},
        }]
    })
    return redirect(url_for("admin_page", message=("Discord test sent." if ok else f"Discord test failed: {msg}")))



# ---------------------------------------------------------------------------
# Decklists, card metadata filters, locations, and vending view
# ---------------------------------------------------------------------------

def _norm_card_name(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


_BASIC_LAND_NAMES = frozenset({
    "plains", "island", "swamp", "mountain", "forest", "wastes",
    "snow-covered plains", "snow-covered island", "snow-covered swamp",
    "snow-covered mountain", "snow-covered forest",
})


def _is_basic_land_name(value: Any) -> bool:
    """Return True for the six basic land names and their snow-covered versions."""
    return _norm_card_name(value) in _BASIC_LAND_NAMES


def _deck_inventory_matches(deck_card: Any, inventory_card: Any, *, fuzzy: bool = False) -> bool:
    """Match exact printings, fuzzy Oracle identities, or generic basic-land requirements."""
    def value(row: Any, key: str) -> Any:
        try:
            return row[key]
        except (KeyError, IndexError, TypeError):
            return None

    deck_name = _norm_card_name(value(deck_card, "name"))
    inv_name = _norm_card_name(value(inventory_card, "name"))
    deck_oracle = str(value(deck_card, "card_oracle_id") or value(deck_card, "oracle_id") or "").strip()
    inv_oracle = str(value(inventory_card, "oracle_id") or "").strip()
    any_printing = bool(value(deck_card, "any_printing"))

    # Fuzzy mode relaxes art/printing identity, not the finish requirement. This
    # keeps foil and nonfoil copies from being silently interchanged or priced
    # against the wrong finish.
    if normalize_finish(value(deck_card, "finish")) != normalize_finish(value(inventory_card, "finish")):
        return False

    if any_printing:
        # Generic basic-land requirements ignore Scryfall ID/set/art but retain
        # the exact land name and finish.
        return bool(deck_name and inv_name and deck_name == inv_name)

    if fuzzy:
        if deck_oracle and inv_oracle:
            return deck_oracle == inv_oracle
        # When either side lacks metadata, normalized name matching remains available.
        return bool(deck_name and inv_name and deck_name == inv_name)
    deck_sid = str(value(deck_card, "scryfall_id") or "").strip()
    inv_sid = str(value(inventory_card, "scryfall_id") or "").strip()
    if deck_sid and inv_sid:
        return deck_sid == inv_sid
    return bool(deck_name and inv_name and deck_name == inv_name)



def _looks_like_uuid(value: Any) -> bool:
    return bool(re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}", str(value or "").strip()))


def _extract_archidekt_id(value: str) -> str | None:
    match = re.search(r"archidekt\.com/decks/(\d+)", value or "", re.I)
    return match.group(1) if match else None


def _extract_moxfield_id(value: str) -> str | None:
    match = re.search(r"moxfield\.com/decks/([A-Za-z0-9_-]+)", value or "", re.I)
    return match.group(1) if match else None


def _clean_tag_list(values: Any, *, limit: int = 30) -> list[str]:
    """Normalize imported/user-entered tags while preserving display casing."""
    if values is None:
        items: list[Any] = []
    elif isinstance(values, str):
        items = re.split(r"[,;|]", values)
    elif isinstance(values, dict):
        if any(k in values for k in ("name", "label", "value")):
            items = [values.get("name") or values.get("label") or values.get("value")]
        else:
            items = [key for key, enabled in values.items() if enabled]
    elif isinstance(values, (list, tuple, set)):
        items = list(values)
    else:
        items = [values]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            item = item.get("name") or item.get("label") or item.get("tag") or item.get("value")
        if item is None:
            continue
        tag = " ".join(str(item).replace("\x00", "").split()).strip().lstrip("#").strip()
        if not tag:
            continue
        tag = tag[:48]
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(tag)
        if len(out) >= limit:
            break
    return out


def _deck_tags_from_payload(payload: dict[str, Any]) -> list[str]:
    tags: list[str] = []
    for field in ("tags", "deckTags", "deck_tags", "deckTagsList", "customTags", "custom_tags"):
        value = payload.get(field)
        if value:
            tags.extend(_clean_tag_list(value))
    return _clean_tag_list(tags)


def _entry_role_tags(entry: dict[str, Any], categories: Any = None) -> list[str]:
    tags: list[str] = []
    if categories:
        tags.extend(_clean_tag_list(categories))
    for field in ("tags", "customTags", "custom_tags", "roleTags", "role_tags", "categories", "categoryTags"):
        value = entry.get(field)
        if value:
            tags.extend(_clean_tag_list(value))
    return _clean_tag_list(tags)


def fetch_archidekt_deck(deck_id: str) -> dict[str, Any]:
    url = f"https://archidekt.com/api/decks/{deck_id}/"
    headers = {"User-Agent": "MTGScannerInventory/1.0 (personal inventory)", "Accept": "application/json"}
    response = requests.get(url, headers=headers, timeout=20)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("cards"), list):
        raise ValueError("Archidekt returned an unexpected deck format.")
    return payload


def fetch_moxfield_deck(deck_id: str) -> dict[str, Any]:
    """Fetch a public Moxfield deck. Private decks still require an exported file."""
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36 MTGScannerInventory/1.0",
        "Accept": "application/json",
        "Referer": "https://www.moxfield.com/",
        "Origin": "https://www.moxfield.com",
    }
    failures: list[str] = []
    for version in ("v3", "v2"):
        url = f"https://api2.moxfield.com/{version}/decks/all/{deck_id}"
        try:
            response = requests.get(url, headers=headers, timeout=20)
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and any(k in payload for k in ("mainboard", "commanders", "boards", "cards")):
                return payload
            failures.append(f"{version} returned an unexpected deck format")
        except (requests.RequestException, ValueError) as exc:
            failures.append(f"{version}: {exc}")
    raise ValueError("Could not fetch this Moxfield deck. Make sure it is public; for private decks, upload a Moxfield JSON/CSV export. " + "; ".join(failures))


def normalize_archidekt_cards(payload: dict[str, Any], include_extra: bool = False) -> list[dict[str, Any]]:
    category_map = {
        str(c.get("name")): c.get("includedInDeck") is not False
        for c in (payload.get("categories") or []) if isinstance(c, dict) and c.get("name")
    }
    raw: list[dict[str, Any]] = []
    excluded = {"sideboard", "maybeboard", "maybe", "considering"}
    for entry in payload.get("cards", []):
        if not isinstance(entry, dict):
            continue
        card_obj = entry.get("card") or {}
        oracle = card_obj.get("oracleCard") or card_obj.get("oracle_card") or {}
        cats = [str(c) for c in (entry.get("categories") or []) if c is not None]
        category = str(entry.get("category") or (cats[0] if cats else "Mainboard"))
        if not include_extra:
            if category.casefold() in excluded or any(c.casefold() in excluded for c in cats):
                continue
            if category_map and cats and not any(category_map.get(c, True) for c in cats):
                continue
        name = oracle.get("name") or card_obj.get("displayName") or card_obj.get("name") or entry.get("name")
        if not name:
            continue
        try:
            qty = max(1, int(entry.get("quantity", entry.get("qty", 1))))
        except (TypeError, ValueError):
            qty = 1
        edition = card_obj.get("edition") if isinstance(card_obj.get("edition"), dict) else {}
        uid = card_obj.get("uid") or card_obj.get("scryfall_id") or card_obj.get("scryfallId")
        sid = str(uid).strip() if _looks_like_uuid(uid) else None
        set_code = (
            edition.get("editionCode") or edition.get("edition_code") or edition.get("setCode") or edition.get("set_code")
            or card_obj.get("setCode") or card_obj.get("set_code")
        )
        collector_number = card_obj.get("collectorNumber") or card_obj.get("collector_number") or card_obj.get("cardNumber")
        finish = _imported_finish(entry, card_obj)
        tcgplayer_id = card_obj.get("tcgplayerId") or card_obj.get("tcgplayer_id") or card_obj.get("tcgplayer")
        role_tags = _entry_role_tags(entry, cats)
        raw.append({
            "name": str(name), "quantity": qty, "scryfall_id": sid,
            "set_code": str(set_code).upper() if set_code else None,
            "collector_number": str(collector_number) if collector_number else None,
            "category": category, "finish": finish,
            "tcgplayer_id": _normalize_tcgplayer_id(tcgplayer_id), "role_tags": role_tags,
        })
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for card in raw:
        key = (_norm_card_name(card["name"]), card.get("scryfall_id"), card.get("set_code"),
               card.get("collector_number"), normalize_finish(card.get("finish")),
               card.get("category") or "Mainboard", tuple(t.casefold() for t in card.get("role_tags", [])))
        if key not in merged:
            merged[key] = dict(card)
        else:
            merged[key]["quantity"] += card["quantity"]
    return list(merged.values())


def normalize_moxfield_deck(payload: dict[str, Any], include_extra: bool = False) -> tuple[list[dict[str, Any]], list[str]]:
    """Normalize a public Moxfield API payload while retaining card tags/categories."""
    boards = payload.get("boards") if isinstance(payload.get("boards"), dict) else {}
    board_specs = (
        ("commanders", "Commander"), ("mainboard", "Mainboard"), ("sideboard", "Sideboard"),
        ("maybeboard", "Maybeboard"), ("considering", "Considering"), ("companions", "Companion"),
    )
    excluded = {"sideboard", "maybeboard", "considering"}
    raw: list[dict[str, Any]] = []
    for board_key, section_name in board_specs:
        board = payload.get(board_key)
        if not board:
            board = boards.get(board_key) or boards.get(board_key.title())
        if not board:
            continue
        if not include_extra and board_key in excluded:
            continue
        entries = list(board.values()) if isinstance(board, dict) else list(board) if isinstance(board, list) else []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            card_obj = entry.get("card") if isinstance(entry.get("card"), dict) else entry
            name = card_obj.get("name") or card_obj.get("displayName") or entry.get("name")
            if not name:
                continue
            try:
                qty = max(1, int(entry.get("quantity", entry.get("qty", entry.get("count", 1)))))
            except (TypeError, ValueError):
                qty = 1
            explicit_section = str(entry.get("board") or entry.get("zone") or entry.get("section") or "").strip()
            category_value = str(entry.get("category") or "").strip()
            structural_categories = {"mainboard", "deck", "commander", "commanders", "sideboard", "maybeboard", "considering", "companion"}
            if explicit_section:
                category = explicit_section[:100]
            elif category_value.casefold() in structural_categories:
                category = category_value[:100]
            else:
                category = section_name
            sid_raw = card_obj.get("scryfall_id") or card_obj.get("scryfallId") or entry.get("scryfall_id") or entry.get("scryfallId")
            sid = str(sid_raw).strip() if _looks_like_uuid(sid_raw) else None
            set_code = card_obj.get("set") or card_obj.get("set_code") or card_obj.get("setCode") or entry.get("set") or entry.get("set_code")
            collector_number = card_obj.get("cn") or card_obj.get("collector_number") or card_obj.get("collectorNumber") or entry.get("cn") or entry.get("collector_number")
            finish = _imported_finish(entry, card_obj)
            tcg_id = card_obj.get("tcgplayerId") or card_obj.get("tcgplayer_id") or entry.get("tcgplayerId")
            role_tags = _entry_role_tags(entry)
            # Some exports expose user tags one level below the card object.
            role_tags = _clean_tag_list(role_tags + _entry_role_tags(card_obj))
            if category.casefold() not in {"mainboard", "sideboard", "maybeboard", "considering", "commander", "companion"}:
                role_tags = _clean_tag_list(role_tags + [category])
            raw.append({
                "name": str(name), "quantity": qty, "scryfall_id": sid,
                "set_code": str(set_code).upper() if set_code else None,
                "collector_number": str(collector_number) if collector_number else None,
                "category": category, "finish": finish,
                "tcgplayer_id": _normalize_tcgplayer_id(tcg_id),
                "role_tags": role_tags,
            })
    # Some clients provide a flat cards array instead of board dictionaries.
    if not raw and isinstance(payload.get("cards"), list):
        for entry in payload["cards"]:
            if not isinstance(entry, dict):
                continue
            section = str(entry.get("board") or entry.get("zone") or "Mainboard")
            if not include_extra and section.casefold() in excluded:
                continue
            card = entry.get("card") if isinstance(entry.get("card"), dict) else entry
            name = card.get("name") or entry.get("name")
            if not name:
                continue
            role_tags = _clean_tag_list(_entry_role_tags(entry) + _entry_role_tags(card))
            try: qty = max(1, int(entry.get("quantity", entry.get("qty", 1)) or 1))
            except (TypeError, ValueError): qty = 1
            sid_raw = card.get("scryfall_id") or card.get("scryfallId")
            raw.append({"name": str(name), "quantity": qty, "scryfall_id": str(sid_raw) if _looks_like_uuid(sid_raw) else None,
                        "set_code": card.get("set") or card.get("set_code"), "collector_number": card.get("cn") or card.get("collector_number"),
                        "category": section, "finish": _imported_finish(entry, card),
                        "tcgplayer_id": _normalize_tcgplayer_id(card.get("tcgplayerId")), "role_tags": role_tags})
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for card in raw:
        key = (_norm_card_name(card["name"]), card.get("scryfall_id"), card.get("set_code"),
               card.get("collector_number"), normalize_finish(card.get("finish")),
               card.get("category") or "Mainboard", tuple(t.casefold() for t in card.get("role_tags", [])))
        if key not in merged:
            merged[key] = dict(card)
        else:
            merged[key]["quantity"] += card["quantity"]
    return list(merged.values()), _deck_tags_from_payload(payload)


def parse_text_decklist(text: str) -> list[dict[str, Any]]:
    """Parse common deck text, including Moxfield-style #Category sections."""
    section = "Mainboard"
    active_tags: list[str] = []
    merged: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] = {}
    structural = {"commander", "commanders", "sideboard", "maybeboard", "mainboard", "deck", "considering", "companion"}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            heading = line.lstrip("#").strip().rstrip(":").strip()
            if heading.casefold() in structural:
                section = heading.title() if heading.casefold() != "mainboard" else "Mainboard"
                active_tags = []
            elif heading:
                # Moxfield-style tagged sections: preserve the heading on each card.
                active_tags = _clean_tag_list(re.split(r"[,;|]", heading))
            continue
        low = line.casefold().rstrip(":")
        if low in structural:
            section = line.rstrip(":").title()
            if low == "mainboard": section = "Mainboard"
            active_tags = []
            continue
        match = re.match(r"^(\d+)(?:\s*x)?\s+(\S.*)$", line, re.I)
        if not match:
            continue
        qty = max(1, int(match.group(1)))
        name = re.sub(r"\s\([A-Za-z0-9]{2,8}\)\s+[0-9]+[A-Za-z*]*$", "", match.group(2).strip()).strip()
        role_tags = _clean_tag_list(active_tags)
        key = (_norm_card_name(name), section, tuple(t.casefold() for t in role_tags))
        if key not in merged:
            merged[key] = {"name": name, "quantity": qty, "scryfall_id": None, "set_code": None,
                           "collector_number": None, "category": section, "role_tags": role_tags}
        else:
            merged[key]["quantity"] += qty
    return list(merged.values())


def parse_deck_csv(text: str, include_extra: bool = False) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse CSV deck/collection exports and preserve tag/category columns when present."""
    reader = csv.DictReader(io.StringIO(text, newline=None))
    if not reader.fieldnames:
        raise ValueError("CSV deck file has no header row.")
    def get(row: dict[str, Any], *keys: str) -> Any:
        lowered = {str(k).strip().casefold(): v for k, v in row.items() if k is not None}
        for key in keys:
            value = lowered.get(key.casefold())
            if value not in (None, ""):
                return value
        return None
    cards: list[dict[str, Any]] = []
    deck_tags: list[str] = []
    for row in reader:
        name = get(row, "name", "card name", "simple name", "product name")
        if not name:
            continue
        section_raw = str(get(row, "board", "zone", "section", "deck section") or "Mainboard").strip()
        category_raw = str(get(row, "category", "categories") or "").strip()
        structural = {"mainboard", "deck", "commander", "commanders", "sideboard", "maybeboard", "considering", "companion"}
        section = category_raw if category_raw.casefold() in structural else section_raw
        if not include_extra and section.casefold() in {"sideboard", "maybeboard", "considering"}:
            continue
        if get(row, "deck tags", "deck_tags", "deck tag"):
            deck_tags.extend(_clean_tag_list(get(row, "deck tags", "deck_tags", "deck tag")))
        role_values: list[str] = []
        for col in ("tags", "tag", "custom tags", "custom_tags", "categories", "card categories", "role tags", "role_tags"):
            if get(row, col): role_values.extend(_clean_tag_list(get(row, col)))
        if category_raw and category_raw.casefold() not in structural:
            role_values.extend(_clean_tag_list(category_raw))
        roles = _clean_tag_list(role_values)
        try: qty = max(1, int(float(get(row, "quantity", "qty", "count", "amount") or 1)))
        except (TypeError, ValueError): qty = 1
        finish_value = get(row, "finish", "printing", "treatment")
        foil_flag = get(row, "foil", "is foil", "is_foil")
        parsed_foil = _import_foil_flag(foil_flag)
        if parsed_foil is not None:
            finish_value = "foil" if parsed_foil else "normal"
        sid_raw = get(row, "scryfall id", "scryfall_id", "scryfall uuid")
        card = {
            "name": str(name).strip(), "quantity": qty,
            "scryfall_id": str(sid_raw).strip() if _looks_like_uuid(sid_raw) else None,
            "set_code": str(get(row, "set code", "set_code", "set") or "").strip().upper() or None,
            "collector_number": str(get(row, "collector number", "collector_number", "collector #", "cn") or "").strip() or None,
            "category": section or "Mainboard", "finish": normalize_finish(finish_value),
            "tcgplayer_id": _normalize_tcgplayer_id(get(row, "tcgplayer id", "tcgplayer_id")), "role_tags": roles,
        }
        cards.append(card)
    return cards, _clean_tag_list(deck_tags)


def deck_cover_directory() -> Path:
    path = DATA_DIR / "deck_covers"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _remove_deck_cover_file(filename: str | None) -> None:
    if filename and re.fullmatch(r"[0-9a-f]{32}\.(?:jpg|jpeg|png|webp)", filename):
        try: (deck_cover_directory() / filename).unlink()
        except OSError: pass


def deck_cover_url(deck: Any) -> str | None:
    filename = deck.get("cover_filename") if hasattr(deck, "get") else None
    sid = deck.get("cover_scryfall_id") if hasattr(deck, "get") else None
    if filename:
        return url_for("deck_cover_file", filename=filename)
    if sid:
        return scryfall_image_url(str(sid))
    return None

def resolve_local_printing(name: str, scryfall_id: str|None=None, set_code: str|None=None, collector_number: str|None=None) -> dict[str,Any]:
    """Resolve an exact printing against the local card-art catalog.

    If set/collector information is supplied it takes precedence over a stale
    Scryfall ID, which is important when editing an imported deck to a different
    printing (for example changing only the collector number).
    """
    fallback = {
        "scryfall_id": str(scryfall_id).strip() if _looks_like_uuid(scryfall_id) else None,
        "name": name,
        "set_code": set_code,
        "collector_number": collector_number,
        "rarity": "Common",
        "tcgplayer_id": None,
    }
    if not DB_ART.exists():
        return fallback
    try:
        conn=sqlite3.connect(DB_ART)
        conn.row_factory=sqlite3.Row
        row=None

        # Exact UUID is authoritative only when the user did not also specify
        # printing fields that intentionally select a different printing.
        if _looks_like_uuid(scryfall_id) and not (set_code or collector_number):
            row=conn.execute(
                "SELECT scryfall_id,name,set_code,rarity,tcgplayer_id,collector_number FROM card_art WHERE scryfall_id=? LIMIT 1",
                (str(scryfall_id).strip(),),
            ).fetchone()

        if row is None:
            clauses=["name = ? COLLATE NOCASE"]
            args=[name]
            if set_code:
                clauses.append("set_code = ? COLLATE NOCASE")
                args.append(str(set_code).strip())
            if collector_number:
                clauses.append("collector_number = ?")
                args.append(str(collector_number).strip())
            rows=conn.execute(
                f"SELECT scryfall_id,name,set_code,rarity,tcgplayer_id,collector_number FROM card_art WHERE {' AND '.join(clauses)} ORDER BY set_code, collector_number LIMIT 12",
                args,
            ).fetchall()
            if len(rows)==1:
                row=rows[0]

        conn.close()
        return dict(row) if row else fallback
    except sqlite3.Error:
        return fallback


def save_deck(
    name: str, source: str, source_url: str | None, cards: list[dict[str, Any]],
    *, deck_tags: list[str] | None = None, person_name: str | None = None,
    format_name: str | None = None,
) -> int:
    now = datetime.now(timezone.utc).isoformat()
    conn = connect_inventory()
    conn.execute(
        "INSERT INTO decklists(name,source,source_url,created_at,updated_at,tags_json,person_name,format) VALUES (?,?,?,?,?,?,?,?)",
        (name, source, source_url, now, now, json.dumps(_clean_tag_list(deck_tags or []), ensure_ascii=False), person_name or "Jonathan", format_name),
    )
    deck_id = int(conn.execute("SELECT last_insert_rowid() FROM decklists").fetchone()[0])
    conn.executemany(
        """INSERT INTO deck_cards
           (deck_id,name,quantity,scryfall_id,set_code,collector_number,category,finish,tcgplayer_id,role_tags_json,any_printing)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        [(deck_id, c["name"], int(c["quantity"]), c.get("scryfall_id"), c.get("set_code"),
          c.get("collector_number"), c.get("category"), normalize_finish(c.get("finish")),
          c.get("tcgplayer_id"), json.dumps(_clean_tag_list(c.get("role_tags") or []), ensure_ascii=False),
          int(bool(c.get("any_printing") or _is_basic_land_name(c.get("name"))))) for c in cards],
    )
    conn.commit()
    conn.close()
    return deck_id


def deck_comparison(deck_id: int, owner: str, fuzzy: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compare deck requirements against every owner's inventory, ordered by allocation priority."""
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_decks import fetch_deck_comparison_data

        conn = connect_app_database()
        try:
            deck, cards, inventory = fetch_deck_comparison_data(conn, deck_id)
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        deck = conn.execute(
            "SELECT name,person_name FROM decklists WHERE id=?", (deck_id,)
        ).fetchone()

        if deck:
            cards = conn.execute(
                """SELECT dc.id,dc.name,dc.quantity,dc.scryfall_id,dc.set_code,dc.collector_number,
                          dc.category,dc.finish,COALESCE(dc.any_printing,0) AS any_printing,
                          COALESCE(dc.proxy_status,'none') AS proxy_status,
                          COALESCE(NULLIF(dc.tcgplayer_id,''), NULLIF(cpm.tcgplayer_id,'')) AS resolved_tcgplayer_id,
                          dc.role_tags_json,cm.oracle_id AS card_oracle_id
                   FROM deck_cards dc
                   LEFT JOIN card_metadata cm ON cm.scryfall_id=dc.scryfall_id
                   LEFT JOIN card_price_mapping cpm ON cpm.scryfall_id=dc.scryfall_id
                   WHERE dc.deck_id=?
                   ORDER BY CASE WHEN LOWER(COALESCE(dc.category,''))='commander' THEN 0 ELSE 1 END,
                            dc.category, dc.name COLLATE NOCASE, dc.id""",
                (deck_id,),
            ).fetchall()
            inventory = conn.execute(
                """SELECT i.id,i.scryfall_id,i.name,i.set_code,i.collector_number,i.finish,
                          i.owner,i.quantity,i.deck_id,COALESCE(i.for_vending,0) AS for_vending,
                          COALESCE(i.location,'Free') AS location,i.tcgplayer_id,
                          cm.oracle_id AS oracle_id,d.name AS assigned_deck_name
                   FROM inventory i
                   LEFT JOIN card_metadata cm ON cm.scryfall_id=i.scryfall_id
                   LEFT JOIN decklists d ON d.id=i.deck_id
                   ORDER BY i.id"""
            ).fetchall()
        else:
            cards = []
            inventory = []

        conn.close()

    if not deck:
        return [], {"required": 0, "owned": 0, "assigned": 0, "free_available": 0,
                    "other_deck_available": 0, "other_people_available": 0,
                    "missing": 0, "complete": False, "fuzzy": fuzzy}

    deck_owner = str(deck["person_name"] or owner or "Jonathan").strip()

    remaining = {int(row["id"]): max(0, int(row["quantity"] or 0)) for row in inventory}
    out: list[dict[str, Any]] = []
    req = have = assigned_total = free_total = other_deck_total = other_people_total = missing_total = 0

    def priority(row: Any) -> int:
        same_owner = str(row["owner"] or "").strip().casefold() == deck_owner.casefold()
        if same_owner and row["deck_id"] is not None and int(row["deck_id"]) == deck_id:
            return 0  # Green: actively in this deck.
        if same_owner and row["deck_id"] is None:
            return 1  # Yellow: owner's free pool.
        if same_owner and row["deck_id"] is not None:
            return 2  # Blue: owner's copy committed to another deck.
        return 3      # Purple: someone else's card; never move ownership automatically.

    status_data = {
        0: ("current", "Current deck"),
        1: ("free", "Free pool"),
        2: ("other-deck", "Another deck"),
        3: ("other-owner", "Other owner's card"),
    }

    for card_row in cards:
        card = dict(card_row)
        required = max(0, int(card.get("quantity") or 0))
        matches = [row for row in inventory
                   if remaining.get(int(row["id"]), 0) > 0
                   and _deck_inventory_matches(card, row, fuzzy=fuzzy)]
        matches.sort(key=lambda row: (priority(row), int(row["id"])))

        assigned = 0
        free_available = 0
        other_deck_available = 0
        other_people_available = 0
        blue_used = 0
        purple_used = 0
        still_needed = required
        sources: list[dict[str, Any]] = []

        for row in matches:
            inv_id = int(row["id"])
            available = remaining.get(inv_id, 0)
            if available <= 0:
                continue
            p = priority(row)
            status, label = status_data[p]
            allocated = 0
            if p == 0:
                allocated = min(still_needed, available)
                assigned += allocated
                still_needed -= allocated
                remaining[inv_id] = available - allocated
            elif p == 1:
                free_available += available
                allocated = min(still_needed, available)
                still_needed -= allocated
                remaining[inv_id] = available - allocated
            elif p == 2:
                other_deck_available += available
                allocated = min(still_needed, available)
                blue_used += allocated
                still_needed -= allocated
                remaining[inv_id] = available - allocated
            else:
                other_people_available += available
                allocated = min(still_needed, available)
                purple_used += allocated
                still_needed -= allocated
                remaining[inv_id] = available - allocated
            sources.append({
                "inventory_id": inv_id, "status": status, "status_label": label,
                "quantity": available, "allocated": allocated,
                "owner": str(row["owner"] or "Unknown owner"),
                "deck_name": str(row["assigned_deck_name"] or "") if row["deck_id"] is not None else "",
                "finish": normalize_finish(row["finish"]),
                "set_code": str(row["set_code"] or ""),
                "collector_number": str(row["collector_number"] or ""),
                "location": str(row["location"] or "Free"),
                "can_move": (str(row["owner"] or "").strip().casefold() == deck_owner.casefold()
                             and not (row["deck_id"] is not None and int(row["deck_id"]) == deck_id)),
            })

        free_used = min(max(0, required - assigned), free_available)
        # Blue copies are still owned by the deck owner; purple copies are owned
        # by someone else. Both prevent a red "need to buy" state, but only the
        # owner's blue copies count toward owned-value pricing.
        owned = assigned + free_used + blue_used
        missing = max(0, required - assigned - free_used - blue_used - purple_used)
        row_status = "current" if assigned else ("free" if free_available else
                     "other-deck" if other_deck_available else
                     "other-owner" if other_people_available else "missing")
        row_status_label = {"current": "In this deck", "free": "Free copy available",
                            "other-deck": "In another deck", "other-owner": "Other person's copy",
                            "missing": "Need to buy"}[row_status]
        raw_role_tags = card.get("role_tags_json")
        if isinstance(raw_role_tags, (str, bytes, bytearray)):
            try:
                raw_role_tags = json.loads(raw_role_tags)
            except (TypeError, json.JSONDecodeError):
                raw_role_tags = []
        role_tags = _clean_tag_list(raw_role_tags)
        out.append({
            "id": card["id"], "name": card["name"], "category": card.get("category") or "Mainboard",
            "role_tags": role_tags, "required": required, "owned": owned, "assigned": assigned,
            "free_available": free_available, "other_deck_available": other_deck_available,
            "other_people_available": other_people_available, "missing": missing,
            "scryfall_id": card.get("scryfall_id"), "set_code": card.get("set_code"),
            "collector_number": card.get("collector_number"), "finish": normalize_finish(card.get("finish")),
            "any_printing": bool(card.get("any_printing")),
            "proxy_status": str(card.get("proxy_status") or "none"),
            "tcgplayer_id": card.get("resolved_tcgplayer_id"),
            "image_url": scryfall_image_url(card.get("scryfall_id")), "fuzzy": fuzzy,
            "sources": sources, "availability_status": row_status,
            "availability_label": row_status_label,
        })
        req += required
        have += owned
        assigned_total += assigned
        free_total += free_available
        other_deck_total += other_deck_available
        other_people_total += other_people_available
        missing_total += missing

    return out, {"required": req, "owned": have, "assigned": assigned_total,
                 "free_available": free_total, "other_deck_available": other_deck_total,
                 "other_people_available": other_people_total, "missing": missing_total,
                 "complete": missing_total == 0, "fuzzy": fuzzy, "owner": deck_owner}


@app.get("/decks")
@admin_required
def decks_page():
    query = str(request.args.get("q") or "").strip().casefold()
    selected_tag = str(request.args.get("tag") or "").strip()
    selected_person = str(request.args.get("person") or "").strip()
    user = current_user()
    editable_owners = _accessible_person_names(user)
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_decks import fetch_deck_list_data

        conn = connect_app_database()
        try:
            rows, owners, locations = fetch_deck_list_data(conn)
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        rows = conn.execute(
            "SELECT d.*,COALESCE(SUM(dc.quantity),0) card_count, "
            "COALESCE((SELECT SUM(i.quantity) FROM inventory i WHERE i.deck_id=d.id),0) "
            "AS allocated_inventory_count FROM decklists d "
            "LEFT JOIN deck_cards dc ON dc.deck_id=d.id "
            "GROUP BY d.id ORDER BY d.updated_at DESC, d.name COLLATE NOCASE"
        ).fetchall()
        owners = active_people(conn)
        locations = [
            r[0] for r in conn.execute(
                "SELECT DISTINCT COALESCE(location,'Free') FROM inventory "
                "ORDER BY COALESCE(location,'Free') COLLATE NOCASE"
            ).fetchall()
        ]
        conn.close()
    if not is_superadmin_user(user):
        allowed_names = {name.casefold() for name in editable_owners}
        rows = [
            row for row in rows
            if str(dict(row).get("person_name") or "").strip().casefold() in allowed_names
        ]
        owners = [name for name in owners if str(name).casefold() in allowed_names]
        if allowed_names:
            owner_marks = ", ".join("?" for _ in allowed_names)
            location_conn = _account_connection()
            try:
                locations = [
                    row["location"] for row in location_conn.execute(
                        f"""SELECT DISTINCT COALESCE(location, 'Free') AS location
                            FROM {_account_table('inventory')}
                            WHERE lower(COALESCE(owner, 'Me')) IN ({owner_marks})
                            ORDER BY location""",
                        [name.casefold() for name in allowed_names],
                    ).fetchall()
                ]
            finally:
                location_conn.close()
        else:
            locations = []
    decks: list[dict[str, Any]] = []
    all_tags: dict[str, str] = {}
    for row in rows:
        deck = dict(row)
        raw_tags = deck.get("tags_json")
        if isinstance(raw_tags, (str, bytes, bytearray)):
            try:
                raw_tags = json.loads(raw_tags or "[]")
            except (TypeError, json.JSONDecodeError):
                raw_tags = []
        deck["tags"] = _clean_tag_list(raw_tags)
        for tag in deck["tags"]:
            all_tags.setdefault(tag.casefold(), tag)
        deck["cover_url"] = deck_cover_url(deck)
        deck["person_name"] = str(deck.get("person_name") or "").strip()
        deck["editable"] = deck["person_name"].casefold() in {name.casefold() for name in editable_owners}
        if query and query not in " ".join([deck.get("name") or "", deck.get("source") or "", deck["person_name"], " ".join(deck["tags"])]).casefold():
            continue
        if selected_tag and selected_tag.casefold() not in {t.casefold() for t in deck["tags"]}:
            continue
        if selected_person and selected_person.casefold() != (deck["person_name"] or "Unassigned").casefold():
            continue
        decks.append(deck)
    current_user_row = current_user()
    default_person = str(current_user_row["person_name"] or "").strip() if current_user_row else ""
    if default_person not in editable_owners:
        default_person = editable_owners[0] if editable_owners else ""
    person_options = sorted({str(d.get("person_name") or "Unassigned") for d in (dict(r) for r in rows)}, key=str.casefold)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for deck in decks:
        group_name = deck.get("person_name") or "Unassigned"
        grouped.setdefault(group_name, []).append(deck)
    deck_groups = sorted(grouped.items(), key=lambda item: (item[0] == "Unassigned", item[0].casefold()))
    return render_template(
        "decks.html", decks=decks, deck_groups=deck_groups, owners=owners, locations=locations,
        message=request.args.get("message", ""), q=request.args.get("q", ""), selected_tag=selected_tag,
        selected_person=selected_person, tag_options=sorted(all_tags.values(), key=str.casefold),
        person_options=person_options, default_person=default_person,
        editable_owners=editable_owners,
        editable_deck_ids={int(deck["id"]) for deck in decks if deck["editable"]},
        postgres_mode=(DATABASE_BACKEND == "postgres"),
    )


@app.post("/decks/import")
@admin_required
def decks_import():
    source_url = str(request.form.get("source_url") or "").strip()
    pasted = request.form.get("deck_text") or ""
    deck_name = str(request.form.get("deck_name") or "").strip()[:200]
    deck_format = " ".join(str(request.form.get("deck_format") or "").split())[:40]
    include_extra = bool(request.form.get("include_extra"))
    add_inventory = bool(request.form.get("add_inventory"))
    store_free = bool(request.form.get("store_free"))
    requested_inventory_owner = str(request.form.get("owner") or "").strip()[:100]
    owner = requested_inventory_owner or "Me"
    location = str(request.form.get("location") or "").strip()[:120]
    source_file = request.files.get("deck_file")
    imported_tags: list[str] = []
    uploaded_payload: dict[str, Any] | None = None
    payload: dict[str, Any] | None = None
    try:
        if source_url:
            archidekt_id = _extract_archidekt_id(source_url)
            moxfield_id = _extract_moxfield_id(source_url)
            if archidekt_id:
                payload = fetch_archidekt_deck(archidekt_id)
                cards = normalize_archidekt_cards(payload, include_extra)
                imported_tags = _deck_tags_from_payload(payload)
                deck_name = deck_name or str(payload.get("name") or f"Archidekt Deck {archidekt_id}")
                source = "archidekt"
            elif moxfield_id:
                payload = fetch_moxfield_deck(moxfield_id)
                cards, imported_tags = normalize_moxfield_deck(payload, include_extra)
                deck_name = deck_name or str(payload.get("name") or payload.get("title") or f"Moxfield Deck {moxfield_id}")
                source = "moxfield"
            else:
                raise ValueError("Enter a valid Archidekt or Moxfield deck URL. Only public decks can be fetched by URL.")
        elif source_file and source_file.filename:
            filename = source_file.filename.lower()
            raw_data = source_file.read()
            try:
                file_text = raw_data.decode("utf-8-sig")
            except UnicodeDecodeError:
                file_text = raw_data.decode("latin-1")
            if filename.endswith(".json"):
                try:
                    uploaded_payload = json.loads(file_text)
                except json.JSONDecodeError as exc:
                    raise ValueError("Uploaded JSON could not be parsed.") from exc
                if not isinstance(uploaded_payload, dict):
                    raise ValueError("Uploaded JSON must contain a deck object.")
                if any(k in uploaded_payload for k in ("mainboard", "commanders", "boards")):
                    cards, imported_tags = normalize_moxfield_deck(uploaded_payload, include_extra)
                    source = "moxfield-json"
                    deck_name = deck_name or str(uploaded_payload.get("name") or uploaded_payload.get("title") or "Imported Moxfield Deck")
                elif isinstance(uploaded_payload.get("cards"), list):
                    cards = normalize_archidekt_cards(uploaded_payload, include_extra)
                    imported_tags = _deck_tags_from_payload(uploaded_payload)
                    source = "archidekt-json"
                    deck_name = deck_name or str(uploaded_payload.get("name") or "Imported Archidekt Deck")
                else:
                    raise ValueError("Unrecognized deck JSON. Expected an Archidekt or Moxfield deck export.")
            elif filename.endswith(".csv"):
                cards, imported_tags = parse_deck_csv(file_text, include_extra)
                source = "deck-csv"
                deck_name = deck_name or Path(source_file.filename).stem[:200] or "Imported Deck"
            elif filename.endswith(".txt"):
                cards = parse_text_decklist(file_text)
                source = "text-file"
                deck_name = deck_name or Path(source_file.filename).stem[:200] or "Imported Deck"
            else:
                raise ValueError("Upload a .json, .csv, or .txt deck export.")
        else:
            cards = parse_text_decklist(pasted)
            source = "text"
            deck_name = deck_name or "Imported Deck"
        if payload is None and uploaded_payload is not None:
            payload = uploaded_payload
        if not deck_format and isinstance(payload, dict):
            source_format = payload.get("format") or payload.get("formatName") or payload.get("format_name")
            if isinstance(source_format, dict):
                source_format = source_format.get("name") or source_format.get("label")
            if isinstance(source_format, str):
                deck_format = " ".join(source_format.split())[:40]
        if not cards:
            raise ValueError("No cards were found in the decklist.")
        deck_tags = _clean_tag_list(imported_tags + _clean_tag_list(request.form.get("deck_tags") or ""))
        deck_person = str(request.form.get("deck_person") or "").strip()[:100]
        if not deck_person:
            current = current_user()
            deck_person = str(current["person_name"] or "").strip() if current else ""
        if not deck_person or not _can_manage_person_name(deck_person):
            raise ValueError("Choose a deck owner assigned to your account.")
        if requested_inventory_owner:
            owner_conn = _account_connection()
            try:
                active_inventory_owner = owner_conn.execute(
                    f"""SELECT 1 FROM {_account_table('people')}
                        WHERE lower(name)=lower(?) AND active IS TRUE LIMIT 1""",
                    (requested_inventory_owner,),
                ).fetchone()
            finally:
                owner_conn.close()
            if not active_inventory_owner:
                raise ValueError("Choose an active collection for imported inventory.")

        if is_superadmin_user(current_user()):
            owner = requested_inventory_owner or deck_person
        else:
            if requested_inventory_owner:
                if not _can_manage_person_name(requested_inventory_owner):
                    raise ValueError("Choose an inventory collection assigned to your account.")
                if requested_inventory_owner.casefold() != deck_person.casefold():
                    raise ValueError("Imported inventory must use the selected deck collection.")
            owner = deck_person

        if DATABASE_BACKEND == "postgres":
            from postgres.postgres_app_db import connect_app_database
            from postgres.postgres_decks import fetch_active_people
            from postgres.postgres_deck_import import import_deck

            conn = connect_app_database()
            try:
                people = set(fetch_active_people(conn))
                if deck_person and deck_person not in people:
                    raise ValueError(
                        f"Deck for person '{deck_person}' is not an active person."
                    )
                if not deck_person:
                    user = current_user()
                    mapped = str(user["person_name"] or "").strip() if user else ""
                    deck_person = (
                        mapped if mapped in people
                        else ("Jonathan" if "Jonathan" in people else (owner if owner in people else ""))
                    )
                if not deck_person:
                    raise ValueError(
                        "A deck owner is required. Add or activate a person named Jonathan first."
                    )

                deck_db_id = import_deck(
                    conn,
                    name=deck_name,
                    source=source,
                    source_url=source_url or None,
                    cards=cards,
                    deck_tags=deck_tags,
                    person_name=deck_person,
                    format_name=deck_format or None,
                    add_inventory=add_inventory,
                    inventory_owner=owner,
                    location=location or "Free",
                    store_free=store_free,
                    price_snapshot=get_tcg_prices() if add_inventory else {},
                    normalize_finish=normalize_finish,
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

            return redirect(url_for(
                "deck_view",
                deck_id=deck_db_id,
                owner=deck_person or owner,
                message=f"Imported {deck_name} with {len(deck_tags)} deck tag(s).",
            ))

        conn = connect_inventory()
        people = set(active_people(conn))
        conn.close()
        if deck_person and deck_person not in people:
            raise ValueError(f"Deck for person '{deck_person}' is not an active person.")
        if not deck_person:
            user = current_user()
            mapped = str(user["person_name"] or "").strip() if user else ""
            deck_person = mapped if mapped in people else ("Jonathan" if "Jonathan" in people else (owner if owner in people else ""))
        if not deck_person:
            raise ValueError("A deck owner is required. Add or activate a person named Jonathan first.")
        resolved_cards = []
        for card in cards:
            resolved = resolve_local_printing(card["name"], card.get("scryfall_id"), card.get("set_code"), card.get("collector_number"))
            merged = dict(card)
            for key, value in resolved.items():
                if value is not None and value != "":
                    merged[key] = value
            merged["role_tags"] = _clean_tag_list(card.get("role_tags") or [])
            resolved_cards.append(merged)
        cards = resolved_cards
        deck_db_id = save_deck(deck_name, source, source_url or None, cards, deck_tags=deck_tags, person_name=deck_person or None, format_name=deck_format or None)
        if add_inventory:
            target_location = location or "Free"
            target_deck_id = None if store_free else deck_db_id
            conn = connect_inventory()
            ensure_people_and_auth(conn)
            if not conn.execute("SELECT 1 FROM people WHERE name=? AND active=1", (owner,)).fetchone():
                conn.close()
                raise ValueError(f"Owner '{owner}' is not active")
            now_iso = datetime.now(timezone.utc).isoformat()
            price_snapshot = get_tcg_prices()
            for card in cards:
                sid = card.get("scryfall_id")
                finish = normalize_finish(card.get("finish"))
                existing = None
                if sid:
                    existing = conn.execute(
                        """SELECT id,price,tcgplayer_id FROM inventory WHERE scryfall_id=? AND owner=?
                           AND IFNULL(NULLIF(finish,''),'normal')=? AND COALESCE(location,'Free')=?
                           AND IFNULL(deck_id,0)=IFNULL(?,0) AND COALESCE(for_vending,0)=0 LIMIT 1""",
                        (sid, owner, finish, target_location, target_deck_id),
                    ).fetchone()
                tcgplayer_id = _normalize_tcgplayer_id(card.get("tcgplayer_id"))
                if existing and not tcgplayer_id:
                    tcgplayer_id = _normalize_tcgplayer_id(existing["tcgplayer_id"])
                current_prices = price_snapshot.get(tcgplayer_id, {}) if tcgplayer_id else {}
                snapshot_price = current_prices.get(finish)
                if snapshot_price is not None:
                    snapshot_price = f"{to_float(snapshot_price):.2f}"
                if existing:
                    conn.execute(
                        """UPDATE inventory SET quantity=quantity+?,scan_time=?,price=COALESCE(?,price),
                           collector_number=COALESCE(?,collector_number),tcgplayer_id=COALESCE(?,tcgplayer_id),deck_id=?,
                           for_vending=CASE WHEN ? IS NOT NULL THEN 0 ELSE for_vending END WHERE id=?""",
                        (int(card["quantity"]), now_iso, snapshot_price, card.get("collector_number"), tcgplayer_id, target_deck_id, target_deck_id, existing["id"]),
                    )
                else:
                    conn.execute(
                        """INSERT INTO inventory(scryfall_id,name,set_code,rarity,price,owner,quantity,scan_time,finish,collector_number,tcgplayer_id,location,deck_id,for_vending)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (sid, card["name"], card.get("set_code") or "", card.get("rarity") or "Common", snapshot_price or "0.00", owner, int(card["quantity"]), now_iso, finish, card.get("collector_number"), tcgplayer_id, target_location, target_deck_id, 0),
                    )
            conn.commit()
            conn.close()
        return redirect(url_for("deck_view", deck_id=deck_db_id, owner=deck_person or owner, message=f"Imported {deck_name} with {len(deck_tags)} deck tag(s)."))
    except Exception as exc:
        return redirect(url_for("decks_page", message=f"Deck import failed: {exc}"))

@app.post("/decks/<int:deck_id>/settings")
@admin_required
def update_deck_settings(deck_id: int):
    if not _can_manage_deck(deck_id):
        return redirect(url_for("decks_page", message="You can only change decks assigned to collections you manage."))
    name = " ".join(str(request.form.get("name") or "").split())[:200]
    if not name:
        return redirect(url_for("deck_view", deck_id=deck_id, message="Deck name cannot be empty."))
    tags = _clean_tag_list(request.form.get("deck_tags") or "")
    deck_format = " ".join(str(request.form.get("format") or "").split())[:40] or None
    person_name = str(request.form.get("person_name") or "").strip()[:100]
    if not _can_manage_person_name(person_name):
        return redirect(url_for("deck_view", deck_id=deck_id, message="You cannot move this deck to a collection you do not manage."))
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_deck_lifecycle import update_deck_settings as pg_update_deck_settings

        conn = connect_app_database()
        status = "error"
        try:
            status = pg_update_deck_settings(
                conn, deck_id, name=name, tags=tags, person_name=person_name,
                format_name=deck_format,
            )
            if status == "updated":
                conn.commit()
                message = "Deck settings saved."
            else:
                conn.rollback()
                message = (
                    "Every deck must have exactly one active owner."
                    if status == "invalid_owner"
                    else "Deck not found."
                )
        except Exception as exc:
            conn.rollback()
            app.logger.exception("PostgreSQL deck settings update failed")
            message = f"Could not save deck settings: {exc}"
        finally:
            conn.close()
        return redirect(url_for("deck_view" if status != "deck_not_found" else "decks_page",
                                deck_id=deck_id, message=message))
    conn = connect_inventory()
    if not conn.execute("SELECT 1 FROM decklists WHERE id=?", (deck_id,)).fetchone():
        conn.close()
        return redirect(url_for("decks_page", message="Deck not found."))
    if not person_name or not conn.execute("SELECT 1 FROM people WHERE name=? COLLATE NOCASE AND active=1", (person_name,)).fetchone():
        conn.close()
        return redirect(url_for("deck_view", deck_id=deck_id, message="Every deck must have exactly one active owner."))
    conn.execute(
        "UPDATE decklists SET name=?, tags_json=?, person_name=?, format=?, updated_at=? WHERE id=?",
        (name, json.dumps(tags, ensure_ascii=False), person_name, deck_format, datetime.now(timezone.utc).isoformat(), deck_id),
    )
    conn.commit()
    conn.close()
    return redirect(url_for("deck_view", deck_id=deck_id, message="Deck settings saved."))


@app.get("/deck-covers/<filename>")
@admin_required
def deck_cover_file(filename: str):
    # Only app-generated names are accepted; never serve arbitrary DATA_DIR files.
    if not re.fullmatch(r"[0-9a-f]{32}\.(?:jpg|jpeg|png|webp)", filename):
        return "Not found", 404
    return send_from_directory(deck_cover_directory(), filename, conditional=True, max_age=3600)


def _valid_cover_upload(upload) -> tuple[bytes, str]:
    if not upload or not upload.filename:
        raise ValueError("Choose an image file to upload.")
    ext = Path(upload.filename).suffix.lower()
    allowed = {".jpg": "jpg", ".jpeg": "jpeg", ".png": "png", ".webp": "webp"}
    if ext not in allowed:
        raise ValueError("Cover image must be JPG, PNG, or WebP.")
    raw = upload.read(5 * 1024 * 1024 + 1)
    if not raw:
        raise ValueError("The selected cover image is empty.")
    if len(raw) > 5 * 1024 * 1024:
        raise ValueError("Cover images must be 5 MB or smaller.")
    valid = (
        (ext in {".jpg", ".jpeg"} and raw.startswith(b"\xff\xd8\xff"))
        or (ext == ".png" and raw.startswith(b"\x89PNG\r\n\x1a\n"))
        or (ext == ".webp" and raw.startswith(b"RIFF") and raw[8:12] == b"WEBP")
    )
    if not valid:
        raise ValueError("The file contents do not match a supported image format.")
    return raw, allowed[ext]


@app.post("/decks/<int:deck_id>/cover")
@admin_required
def update_deck_cover(deck_id: int):
    if not _can_manage_deck(deck_id):
        return redirect(url_for("decks_page", message="You can only change decks assigned to collections you manage."))
    mode = str(request.form.get("cover_mode") or "none").strip().lower()
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database

        conn = connect_app_database()
        new_filename = None
        old_filename = None
        try:
            deck = conn.execute(
                """
                SELECT cover_filename
                FROM app.decklists
                WHERE id = ? AND game_id = 'mtg'
                FOR UPDATE
                """,
                (deck_id,),
            ).fetchone()
            if not deck:
                conn.rollback()
                return redirect(url_for("decks_page", message="Deck not found."))
            old_filename = deck["cover_filename"]
            if mode == "keep":
                conn.rollback()
                return redirect(url_for("deck_view", deck_id=deck_id, message="Current cover kept."))

            new_filename = None
            cover_scryfall_id = None
            cover_printing_id = None
            if mode == "upload":
                raw, ext = _valid_cover_upload(request.files.get("cover_image"))
                new_filename = f"{uuid4().hex}.{ext}"
                (deck_cover_directory() / new_filename).write_bytes(raw)
            elif mode == "card":
                cover_scryfall_id = str(
                    request.form.get("cover_scryfall_id") or ""
                ).strip()
                row = conn.execute(
                    """
                    SELECT e.printing_id
                    FROM app.deck_cards AS dc
                    LEFT JOIN catalog.external_ids AS e
                      ON e.game_id = dc.game_id
                     AND e.provider_id = 'scryfall'
                     AND e.entity_type = 'printing'
                     AND e.external_id_type = 'scryfall_id'
                     AND e.external_id = dc.scryfall_id
                    WHERE dc.deck_id = ?
                      AND dc.game_id = 'mtg'
                      AND dc.scryfall_id = ?
                    LIMIT 1
                    """,
                    (deck_id, cover_scryfall_id),
                ).fetchone()
                if not cover_scryfall_id or not row:
                    raise ValueError("Choose a card printing that is actually in this deck.")
                cover_printing_id = row["printing_id"]
            elif mode != "none":
                raise ValueError("Choose uploaded image, card image, or no cover.")

            conn.execute(
                """
                UPDATE app.decklists
                SET cover_filename = ?, cover_scryfall_id = ?,
                    cover_printing_id = ?, updated_at = now()
                WHERE id = ? AND game_id = 'mtg'
                """,
                (new_filename, cover_scryfall_id, cover_printing_id, deck_id),
            )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            if new_filename:
                try:
                    (deck_cover_directory() / new_filename).unlink()
                except OSError:
                    pass
            app.logger.warning("PostgreSQL deck cover update failed: %s", exc)
            return redirect(url_for("deck_view", deck_id=deck_id,
                                    message=f"Could not update deck cover: {exc}"))
        finally:
            conn.close()

        if old_filename and old_filename != new_filename:
            _remove_deck_cover_file(old_filename)
        return redirect(url_for("deck_view", deck_id=deck_id, message="Deck cover updated."))

    conn = connect_inventory()
    deck = conn.execute("SELECT cover_filename FROM decklists WHERE id=?", (deck_id,)).fetchone()
    if not deck:
        conn.close()
        return redirect(url_for("decks_page", message="Deck not found."))
    old_filename = deck["cover_filename"]
    if mode == "keep":
        conn.close()
        return redirect(url_for("deck_view", deck_id=deck_id, message="Current cover kept."))
    new_filename = None
    cover_scryfall_id = None
    try:
        if mode == "upload":
            raw, ext = _valid_cover_upload(request.files.get("cover_image"))
            new_filename = f"{uuid4().hex}.{ext}"
            cover_path = deck_cover_directory() / new_filename
            cover_path.write_bytes(raw)
        elif mode == "card":
            cover_scryfall_id = str(request.form.get("cover_scryfall_id") or "").strip()
            row = conn.execute(
                "SELECT 1 FROM deck_cards WHERE deck_id=? AND scryfall_id=? LIMIT 1",
                (deck_id, cover_scryfall_id),
            ).fetchone()
            if not cover_scryfall_id or not row:
                raise ValueError("Choose a card printing that is actually in this deck.")
        elif mode != "none":
            raise ValueError("Choose uploaded image, card image, or no cover.")
        conn.execute(
            "UPDATE decklists SET cover_filename=?, cover_scryfall_id=?, updated_at=? WHERE id=?",
            (new_filename, cover_scryfall_id, datetime.now(timezone.utc).isoformat(), deck_id),
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        if new_filename:
            try: (deck_cover_directory() / new_filename).unlink()
            except OSError: pass
        conn.close()
        return redirect(url_for("deck_view", deck_id=deck_id, message=f"Could not update cover: {exc}"))
    conn.close()
    if old_filename and old_filename != new_filename:
        _remove_deck_cover_file(old_filename)
    return redirect(url_for("deck_view", deck_id=deck_id, message="Deck cover updated."))


@app.get("/decks/<int:deck_id>")
@admin_required
def deck_view(deck_id:int):
    if not _can_access_deck(deck_id):
        return render_template("login.html", next_url="", error="You do not have access to this deck."), 403
    fuzzy = request.args.get("fuzzy", "0").strip().lower() in {"1", "true", "yes", "on"}

    user = current_user()
    mapped_person = str(user["person_name"] or "").strip() if user else ""

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_decks import fetch_deck_detail_data

        conn = connect_app_database()
        try:
            deck_row, owners, deck_cards_rows = fetch_deck_detail_data(
                conn, deck_id
            )
        finally:
            conn.close()

        default_owner = mapped_person if mapped_person in owners else (
            "Jonathan" if "Jonathan" in owners else (owners[0] if owners else "")
        )
    else:
        conn = connect_inventory()
        deck_row = conn.execute(
            "SELECT * FROM decklists WHERE id=?", (deck_id,)
        ).fetchone()
        owners = active_people(conn)

        default_owner = mapped_person if mapped_person in owners else (
            "Jonathan" if "Jonathan" in owners else (owners[0] if owners else "")
        )

        # Preserve the legacy SQLite fallback. PostgreSQL GET requests remain read-only.
        if deck_row and not str(deck_row["person_name"] or "").strip() and default_owner:
            conn.execute(
                "UPDATE decklists SET person_name=?, updated_at=? "
                "WHERE id=? AND (person_name IS NULL OR TRIM(person_name)='')",
                (default_owner, datetime.now(timezone.utc).isoformat(), deck_id),
            )
            conn.commit()
            deck_row = conn.execute(
                "SELECT * FROM decklists WHERE id=?", (deck_id,)
            ).fetchone()

        deck_cards_rows = conn.execute(
            "SELECT * FROM deck_cards WHERE deck_id=? "
            "ORDER BY CASE WHEN LOWER(COALESCE(category,''))='commander' "
            "THEN 0 ELSE 1 END, category, name COLLATE NOCASE, id",
            (deck_id,),
        ).fetchall()
        conn.close()
    if not deck_row:
        return redirect(url_for("decks_page", message="Deck not found."))
    deck = dict(deck_row)
    raw_tags = deck.get("tags_json")
    if isinstance(raw_tags, (str, bytes, bytearray)):
        try:
            raw_tags = json.loads(raw_tags or "[]")
        except (TypeError, json.JSONDecodeError):
            raw_tags = []
    deck["tags"] = _clean_tag_list(raw_tags)
    deck["cover_url"] = deck_cover_url(deck)
    deck_cards: list[dict[str, Any]] = []
    for row in deck_cards_rows:
        card = dict(row)
        raw_role_tags = card.get("role_tags_json")
        if isinstance(raw_role_tags, (str, bytes, bytearray)):
            try:
                raw_role_tags = json.loads(raw_role_tags or "[]")
            except (TypeError, json.JSONDecodeError):
                raw_role_tags = []
        card["role_tags"] = _clean_tag_list(raw_role_tags)
        deck_cards.append(card)
    cover_cards = [card for card in deck_cards if card.get("scryfall_id")]
    owner = str(deck.get("person_name") or default_owner or "Jonathan").strip()
    comparison, stats = deck_comparison(deck_id, owner, fuzzy=fuzzy)
    deck_editable = _can_manage_deck(deck_id, user)
    editable_owners = _accessible_person_names(user)
    price_snapshot = get_tcg_prices()
    for item in comparison:
        tcg_id = str(item.get("tcgplayer_id") or "").strip()
        price_row = price_snapshot.get(tcg_id, {}) if tcg_id else {}
        item["price"] = price_row.get(normalize_finish(item.get("finish")))
    price_summary = deck_price_summary(comparison, price_snapshot)
    price_meta = get_price_meta()
    return render_template(
        "deck_view.html", deck=deck, deck_cards=deck_cards, comparison=comparison, stats=stats,
        price_summary=price_summary, price_meta=price_meta,
        owners=owners, selected_owner=owner, fuzzy=fuzzy, cover_cards=cover_cards,
        message=request.args.get("message", ""),
        deck_editable=deck_editable,
        editable_owners=editable_owners,
        postgres_mode=(DATABASE_BACKEND == "postgres"),
    )


@app.post("/decks/<int:deck_id>/cards/<int:card_id>/edit")
@admin_required
def edit_deck_card(deck_id:int, card_id:int):
    if not _can_manage_deck(deck_id):
        return redirect(url_for("decks_page", message="You can only change decks assigned to collections you manage."))
    if DATABASE_BACKEND == "postgres":
        name = " ".join(str(request.form.get("name") or "").strip().split())
        if not name:
            return redirect(url_for(
                "deck_view", deck_id=deck_id,
                message="Card name cannot be empty.",
            ))

        try:
            quantity = max(1, int(request.form.get("quantity") or 1))
        except (TypeError, ValueError):
            quantity = 1

        set_code = str(request.form.get("set_code") or "").strip().upper()[:20] or None
        collector = str(request.form.get("collector_number") or "").strip()[:30] or None
        category = str(request.form.get("category") or "Mainboard").strip()[:100] or "Mainboard"
        role_tags = _clean_tag_list(request.form.get("role_tags") or "")
        finish = normalize_finish(request.form.get("finish"))
        any_printing = str(request.form.get("any_printing") or "0").strip().lower() in {"1", "true", "yes", "on"}
        proxy_status_raw = str(request.form.get("proxy_status") or "").strip().lower()
        if proxy_status_raw and proxy_status_raw not in {"none", "wanted", "proxied"}:
            return redirect(url_for("deck_view", deck_id=deck_id, message="Choose a valid proxy status."))
        proxy_status = proxy_status_raw or None
        scryfall_id = str(request.form.get("scryfall_id") or "").strip() or None
        tcgplayer_id = _normalize_tcgplayer_id(request.form.get("tcgplayer_id"))

        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_deck_cards import edit_deck_card as edit_postgres_deck_card

        conn = connect_app_database()
        try:
            result = edit_postgres_deck_card(
                conn, deck_id, card_id,
                {
                    "name": name,
                    "quantity": quantity,
                    "set_code": set_code,
                    "collector_number": collector,
                    "category": category,
                    "role_tags": role_tags,
                    "finish": finish,
                    "any_printing": any_printing,
                    "proxy_status": proxy_status,
                    "scryfall_id": scryfall_id,
                    "tcgplayer_id": tcgplayer_id,
                },
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        if result["status"] == "deck_not_found":
            return redirect(url_for("decks_page", message="Deck not found."))
        if result["status"] == "card_not_found":
            return redirect(url_for(
                "deck_view", deck_id=deck_id,
                message="Deck card not found.",
            ))
        return redirect(url_for(
            "deck_view", deck_id=deck_id,
            message=f"Updated {result['name']}.",
        ))

    name=" ".join(str(request.form.get("name") or "").strip().split())
    if not name:
        return redirect(url_for("deck_view",deck_id=deck_id,message="Card name cannot be empty."))
    try:
        qty=max(1,int(request.form.get("quantity") or 1))
    except (TypeError,ValueError):
        qty=1
    set_code=str(request.form.get("set_code") or "").strip().upper()[:20] or None
    collector=str(request.form.get("collector_number") or "").strip()[:30] or None
    category=str(request.form.get("category") or "Mainboard").strip()[:100] or "Mainboard"
    role_tags = _clean_tag_list(request.form.get("role_tags") or "")
    finish=normalize_finish(request.form.get("finish"))
    any_printing = request.form.get("any_printing", "0").strip().lower() in {"1", "true", "yes", "on"}
    proxy_status_raw = str(request.form.get("proxy_status") or "").strip().lower()
    if proxy_status_raw and proxy_status_raw not in {"none", "wanted", "proxied"}:
        return redirect(url_for("deck_view", deck_id=deck_id, message="Choose a valid proxy status."))
    proxy_status = proxy_status_raw or None
    scryfall_id=str(request.form.get("scryfall_id") or "").strip() or None
    tcgplayer_id=_normalize_tcgplayer_id(request.form.get("tcgplayer_id"))

    # Re-resolve the exact printing when a set/collector or Scryfall ID was supplied.
    if set_code or collector or scryfall_id:
        resolved=resolve_local_printing(name,scryfall_id,set_code,collector)
        if resolved.get("scryfall_id"):
            scryfall_id=resolved.get("scryfall_id")
            name=resolved.get("name") or name
            set_code=resolved.get("set_code") or set_code
            collector=resolved.get("collector_number") or collector
            tcgplayer_id=resolved.get("tcgplayer_id") or tcgplayer_id

    conn=connect_inventory()
    if not conn.execute("SELECT 1 FROM decklists WHERE id=?",(deck_id,)).fetchone():
        conn.close(); return redirect(url_for("decks_page",message="Deck not found."))
    conn.execute(
        """UPDATE deck_cards SET name=?,quantity=?,scryfall_id=?,set_code=?,collector_number=?,category=?,finish=?,tcgplayer_id=?,role_tags_json=?,any_printing=?,proxy_status=COALESCE(?,proxy_status)
           WHERE id=? AND deck_id=?""",
        (name,qty,scryfall_id,set_code,collector,category,finish,tcgplayer_id,json.dumps(role_tags, ensure_ascii=False),int(any_printing),proxy_status,card_id,deck_id),
    )
    conn.execute("UPDATE decklists SET updated_at=? WHERE id=?",(datetime.now(timezone.utc).isoformat(),deck_id))
    conn.commit(); conn.close()
    return redirect(url_for("deck_view",deck_id=deck_id,message=f"Updated {name}."))


@app.post("/decks/<int:deck_id>/cards/add")
@admin_required
def add_deck_card(deck_id:int):
    if not _can_manage_deck(deck_id):
        return redirect(url_for("decks_page", message="You can only change decks assigned to collections you manage."))
    if DATABASE_BACKEND == "postgres":
        name = " ".join(str(request.form.get("name") or "").strip().split())
        if not name:
            return redirect(url_for(
                "deck_view", deck_id=deck_id,
                message="Card name cannot be empty.",
            ))

        try:
            quantity = max(1, int(request.form.get("quantity") or 1))
        except (TypeError, ValueError):
            quantity = 1

        set_code = str(request.form.get("set_code") or "").strip().upper()[:20] or None
        collector = str(request.form.get("collector_number") or "").strip()[:30] or None
        category = str(request.form.get("category") or "Mainboard").strip()[:100] or "Mainboard"
        role_tags = _clean_tag_list(request.form.get("role_tags") or "")
        finish = normalize_finish(request.form.get("finish"))
        tcgplayer_id = _normalize_tcgplayer_id(request.form.get("tcgplayer_id"))
        scryfall_id = str(request.form.get("scryfall_id") or "").strip() or None

        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_deck_cards import add_deck_card as add_postgres_deck_card

        conn = connect_app_database()
        try:
            result = add_postgres_deck_card(
                conn, deck_id,
                {
                    "name": name,
                    "quantity": quantity,
                    "set_code": set_code,
                    "collector_number": collector,
                    "category": category,
                    "role_tags": role_tags,
                    "finish": finish,
                    "scryfall_id": scryfall_id,
                    "tcgplayer_id": tcgplayer_id,
                },
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        if result["status"] == "deck_not_found":
            return redirect(url_for("decks_page", message="Deck not found."))
        return redirect(url_for(
            "deck_view", deck_id=deck_id,
            message=f"Added {result['name']} to the deck.",
        ))

    name=" ".join(str(request.form.get("name") or "").strip().split())
    if not name:
        return redirect(url_for("deck_view",deck_id=deck_id,message="Card name cannot be empty."))
    try: qty=max(1,int(request.form.get("quantity") or 1))
    except (TypeError,ValueError): qty=1
    set_code=str(request.form.get("set_code") or "").strip().upper()[:20] or None
    collector=str(request.form.get("collector_number") or "").strip()[:30] or None
    category=str(request.form.get("category") or "Mainboard").strip()[:100] or "Mainboard"
    role_tags = _clean_tag_list(request.form.get("role_tags") or "")
    finish=normalize_finish(request.form.get("finish"))
    tcgplayer_id=_normalize_tcgplayer_id(request.form.get("tcgplayer_id"))
    scryfall_id=str(request.form.get("scryfall_id") or "").strip() or None
    if set_code or collector or scryfall_id:
        resolved=resolve_local_printing(name,scryfall_id,set_code,collector)
        if resolved.get("scryfall_id"):
            scryfall_id=resolved.get("scryfall_id"); name=resolved.get("name") or name; set_code=resolved.get("set_code") or set_code; collector=resolved.get("collector_number") or collector; tcgplayer_id=resolved.get("tcgplayer_id") or tcgplayer_id
    conn=connect_inventory()
    if not conn.execute("SELECT 1 FROM decklists WHERE id=?",(deck_id,)).fetchone():
        conn.close(); return redirect(url_for("decks_page",message="Deck not found."))
    any_printing = _is_basic_land_name(name)
    conn.execute("INSERT INTO deck_cards(deck_id,name,quantity,scryfall_id,set_code,collector_number,category,finish,tcgplayer_id,role_tags_json,any_printing) VALUES (?,?,?,?,?,?,?,?,?,?,?)",(deck_id,name,qty,scryfall_id,set_code,collector,category,finish,tcgplayer_id,json.dumps(role_tags, ensure_ascii=False),int(any_printing)))
    conn.execute("UPDATE decklists SET updated_at=? WHERE id=?",(datetime.now(timezone.utc).isoformat(),deck_id)); conn.commit(); conn.close()
    return redirect(url_for("deck_view",deck_id=deck_id,message=f"Added {name} to the deck."))


@app.post("/decks/<int:deck_id>/cards/<int:card_id>/delete")
@admin_required
def delete_deck_card(deck_id:int, card_id:int):
    if not _can_manage_deck(deck_id):
        return redirect(url_for("decks_page", message="You can only change decks assigned to collections you manage."))
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_deck_cards import delete_deck_card as delete_postgres_deck_card

        conn = connect_app_database()
        try:
            result = delete_postgres_deck_card(conn, deck_id, card_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        if result["status"] == "deck_not_found":
            return redirect(url_for("decks_page", message="Deck not found."))
        if result["status"] == "deleted":
            released_quantity = int(result.get("released_quantity") or 0)
            message = "Removed card from deck."
            if released_quantity:
                message += f" Returned {released_quantity} matching inventory copies to your free pool."
        else:
            message = "Deck card not found."
        return redirect(url_for("deck_view", deck_id=deck_id, message=message))

    conn = connect_inventory()
    try:
        conn.execute("BEGIN IMMEDIATE")
        requirement = conn.execute(
            """
            SELECT
                dc.id, dc.name, dc.scryfall_id, dc.finish,
                COALESCE(dc.any_printing, 0) AS any_printing,
                cm.oracle_id AS card_oracle_id
            FROM deck_cards AS dc
            LEFT JOIN card_metadata AS cm
              ON cm.scryfall_id = dc.scryfall_id
            WHERE dc.id = ? AND dc.deck_id = ?
            """,
            (card_id, deck_id),
        ).fetchone()
        if requirement is None:
            conn.rollback()
            return redirect(url_for("deck_view", deck_id=deck_id, message="Deck card not found."))

        assigned = conn.execute(
            """
            SELECT
                i.id, i.name, i.scryfall_id, i.finish, i.quantity,
                i.owner, i.location, cm.oracle_id
            FROM inventory AS i
            LEFT JOIN card_metadata AS cm
              ON cm.scryfall_id = i.scryfall_id
            WHERE i.deck_id = ?
            ORDER BY i.id
            """,
            (deck_id,),
        ).fetchall()
        released_rows = [
            row for row in assigned
            if _deck_inventory_matches(requirement, row, fuzzy=False)
        ]
        released_ids = [int(row["id"]) for row in released_rows]
        released_quantity = sum(
            max(0, int(row["quantity"] or 0)) for row in released_rows
        )
        if released_ids:
            marks = ",".join("?" for _ in released_ids)
            conn.execute(
                f"UPDATE inventory SET deck_id=NULL WHERE deck_id=? AND id IN ({marks})",
                (deck_id, *released_ids),
            )

        deleted = conn.execute(
            "DELETE FROM deck_cards WHERE id=? AND deck_id=?",
            (card_id, deck_id),
        )
        if deleted.rowcount:
            conn.execute(
                "UPDATE decklists SET updated_at=? WHERE id=?",
                (datetime.now(timezone.utc).isoformat(), deck_id),
            )
        conn.commit()
        message = "Removed card from deck."
        if deleted.rowcount and released_quantity:
            message += f" Returned {released_quantity} matching inventory copies to your free pool."
        elif not deleted.rowcount:
            message = "Deck card not found."
        return redirect(url_for("deck_view", deck_id=deck_id, message=message))
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()



@app.post("/decks/<int:deck_id>/cards/bulk")
@admin_required
def bulk_update_deck_cards(deck_id: int):
    """Apply deck-card-only bulk edits; client IDs are always scoped to this deck."""
    if not _can_manage_deck(deck_id):
        return redirect(url_for("decks_page", message="You can only change decks assigned to collections you manage."))

    requested_ids = request.form.getlist("card_ids")
    card_ids: list[int] = []
    for raw in requested_ids[:500]:
        try:
            card_id = int(raw)
        except (TypeError, ValueError):
            continue
        if card_id > 0 and card_id not in card_ids:
            card_ids.append(card_id)
    if not card_ids:
        return redirect(url_for("deck_view", deck_id=deck_id, message="Select at least one deck card first."))

    action = str(request.form.get("action") or "").strip().lower()
    if action == "proxy_status":
        value = str(request.form.get("proxy_status") or "").strip().lower()
        if value not in {"none", "wanted", "proxied"}:
            return redirect(url_for("deck_view", deck_id=deck_id, message="Choose a valid proxy status."))
        column, update_value = "proxy_status", value
    elif action == "section":
        value = " ".join(str(request.form.get("category") or "").replace("\x00", "").split())[:100]
        if not value:
            return redirect(url_for("deck_view", deck_id=deck_id, message="Choose a deck section."))
        column, update_value = "category", value
    else:
        return redirect(url_for("deck_view", deck_id=deck_id, message="Choose a supported bulk action."))

    conn = _account_connection()
    try:
        table = _account_table("deck_cards")
        game_filter = " AND game_id='mtg'" if DATABASE_BACKEND == "postgres" else ""
        marks = ", ".join("?" for _ in card_ids)
        cursor = conn.execute(
            f"UPDATE {table} SET {column} = ? WHERE deck_id = ? AND id IN ({marks}){game_filter}",
            [update_value, deck_id, *card_ids],
        )
        updated = max(0, int(cursor.rowcount or 0))
        if updated:
            if DATABASE_BACKEND == "postgres":
                conn.execute(
                    "UPDATE app.decklists SET updated_at = now() WHERE id = ? AND game_id = 'mtg'",
                    (deck_id,),
                )
            else:
                conn.execute(
                    "UPDATE decklists SET updated_at = ? WHERE id = ?",
                    (datetime.now(timezone.utc).isoformat(), deck_id),
                )
        conn.commit()
    except Exception:
        conn.rollback()
        app.logger.exception("Deck-card bulk update failed")
        return redirect(url_for("deck_view", deck_id=deck_id, message="The bulk update failed; no changes were saved."))
    finally:
        conn.close()

    action_label = "proxy status" if action == "proxy_status" else "deck section"
    return redirect(url_for(
        "deck_view", deck_id=deck_id,
        message=f"Updated {updated} selected card row(s): {action_label} set to {update_value}.",
    ))


@app.get("/decks/<int:deck_id>/proxies.csv")
@admin_required
def deck_proxy_csv(deck_id: int):
    """Export only cards explicitly marked wanted for proxying."""
    if not _can_access_deck(deck_id):
        return "You do not have access to this deck.", 403

    conn = _account_connection()
    try:
        table = _account_table("deck_cards")
        game_filter = " AND game_id='mtg'" if DATABASE_BACKEND == "postgres" else ""
        rows = conn.execute(
            f"""
            SELECT name, quantity, scryfall_id, set_code, collector_number,
                   category, finish, proxy_status
            FROM {table}
            WHERE deck_id = ? AND proxy_status = 'wanted'{game_filter}
            ORDER BY lower(COALESCE(category, '')), lower(name), id
            """,
            (deck_id,),
        ).fetchall()
    finally:
        conn.close()

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([
        "quantity", "name", "set_code", "collector_number",
        "scryfall_id", "finish", "section",
    ])
    for row in rows:
        writer.writerow([
            row["quantity"], row["name"], row["set_code"] or "",
            row["collector_number"] or "", row["scryfall_id"] or "",
            normalize_finish(row["finish"]), row["category"] or "Mainboard",
        ])
    response = send_file(
        io.BytesIO(output.getvalue().encode("utf-8-sig")),
        mimetype="text/csv; charset=utf-8",
        as_attachment=True,
        download_name=f"deck_{deck_id}_proxy-list.csv",
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _deck_available_free_rows(conn: sqlite3.Connection, deck_card: sqlite3.Row, owner: str, fuzzy: bool = False):
    deck_data = dict(deck_card)
    if deck_data.get("scryfall_id"):
        meta = conn.execute("SELECT oracle_id FROM card_metadata WHERE scryfall_id=?", (deck_data["scryfall_id"],)).fetchone()
        deck_data["card_oracle_id"] = str(meta["oracle_id"] or "").strip() if meta else ""
    rows = conn.execute(
        """SELECT i.*,cm.oracle_id AS oracle_id FROM inventory i
           LEFT JOIN card_metadata cm ON cm.scryfall_id=i.scryfall_id
           WHERE i.owner=? AND i.deck_id IS NULL ORDER BY i.id""",
        (owner,),
    ).fetchall()
    return [row for row in rows if _deck_inventory_matches(deck_data, row, fuzzy=fuzzy)]


@app.post("/decks/<int:deck_id>/assign-free")
@admin_required
def assign_free_to_deck(deck_id:int):
    if not _can_manage_deck(deck_id):
        return redirect(url_for("decks_page", message="You can only change decks assigned to collections you manage."))
    fuzzy=str(request.form.get("fuzzy") or "0").strip().lower() in {"1","true","yes","on"}
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_deck_lifecycle import assign_free_to_deck as pg_assign_free_to_deck

        conn = connect_app_database()
        owner = ""
        try:
            result = pg_assign_free_to_deck(conn, deck_id, fuzzy=fuzzy)
            if result["status"] == "assigned":
                conn.commit()
                owner = result["owner"]
                moved = int(result["moved"])
                requested = int(result["requested"])
                message = (
                    f"Assigned {moved} card(s) from the unassigned pool to this deck. "
                    "Physical storage locations were preserved."
                )
                if moved < requested:
                    message += (
                        f" {requested - moved} still need unassigned copies "
                        "matching the deck."
                    )
            else:
                conn.rollback()
                message = (
                    "Deck not found."
                    if result["status"] == "deck_not_found"
                    else "This deck needs an active owner before cards can be assigned."
                )
        except Exception as exc:
            conn.rollback()
            app.logger.exception("PostgreSQL free-pool deck allocation failed")
            message = f"Could not assign cards: {exc}"
        finally:
            conn.close()
        return redirect(url_for(
            "deck_view" if owner or message != "Deck not found." else "decks_page",
            deck_id=deck_id, owner=owner, fuzzy="1" if fuzzy else "0",
            message=message,
        ))

    conn=connect_inventory()
    deck=conn.execute("SELECT * FROM decklists WHERE id=?",(deck_id,)).fetchone()
    if not deck:
        conn.close(); return redirect(url_for("decks_page",message="Deck not found."))
    owner=str(deck["person_name"] or "Jonathan").strip()
    moved=0; requested=0
    cards=conn.execute("SELECT * FROM deck_cards WHERE deck_id=? ORDER BY id",(deck_id,)).fetchall()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for dc in cards:
            finish=normalize_finish(dc["finish"])
            sid=str(dc["scryfall_id"] or "").strip()
            deck_data = dict(dc)
            if sid:
                oracle_row=conn.execute("SELECT oracle_id FROM card_metadata WHERE scryfall_id=?",(sid,)).fetchone()
                deck_data["card_oracle_id"] = str(oracle_row["oracle_id"] or "").strip() if oracle_row else ""
            assigned_rows = conn.execute(
                """SELECT i.*,cm.oracle_id AS oracle_id FROM inventory i
                   LEFT JOIN card_metadata cm ON cm.scryfall_id=i.scryfall_id
                   WHERE i.owner=? AND i.deck_id=? ORDER BY i.id""", (owner,deck_id)
            ).fetchall()
            already = sum(int(row["quantity"] or 0) for row in assigned_rows
                          if _deck_inventory_matches(deck_data,row,fuzzy=fuzzy))
            need=max(0,int(dc["quantity"] or 0)-already)
            requested+=need
            if not need: continue
            for inv in _deck_available_free_rows(conn,dc,owner,fuzzy=fuzzy):
                if need<=0: break
                source_qty=int(inv["quantity"] or 0)
                if source_qty<=0: continue
                take=min(need,source_qty)
                if take==source_qty:
                    conn.execute("UPDATE inventory SET deck_id=?, for_vending=0 WHERE id=?",(deck_id,inv["id"]))
                else:
                    conn.execute("UPDATE inventory SET quantity=quantity-? WHERE id=?",(take,inv["id"]))
                    target=None
                    source_finish=normalize_finish(inv["finish"])
                    source_sid=str(inv["scryfall_id"] or "").strip()
                    if source_sid:
                        target=conn.execute(
                            """SELECT id FROM inventory WHERE owner=? AND deck_id=? AND COALESCE(location,'Free')=? AND scryfall_id=?
                               AND COALESCE(set_code,'')=COALESCE(?,'') AND COALESCE(collector_number,'')=COALESCE(?,'')
                               AND IFNULL(NULLIF(finish,''),'normal')=? AND COALESCE(for_vending,0)=0 LIMIT 1""",
                            (owner,deck_id,inv["location"],source_sid,inv["set_code"],inv["collector_number"],source_finish)
                        ).fetchone()
                    else:
                        target=conn.execute(
                            """SELECT id FROM inventory WHERE owner=? AND deck_id=? AND COALESCE(location,'Free')=? AND name=? COLLATE NOCASE
                               AND COALESCE(set_code,'')=COALESCE(?,'') AND COALESCE(collector_number,'')=COALESCE(?,'')
                               AND IFNULL(NULLIF(finish,''),'normal')=? AND COALESCE(for_vending,0)=0 LIMIT 1""",
                            (owner,deck_id,inv["location"],inv["name"],inv["set_code"],inv["collector_number"],source_finish)
                        ).fetchone()
                    if target:
                        conn.execute("UPDATE inventory SET quantity=quantity+? WHERE id=?",(take,target["id"]))
                    else:
                        conn.execute(
                            """INSERT INTO inventory(scryfall_id,name,set_code,rarity,price,owner,quantity,scan_time,finish,collector_number,tcgplayer_id,location,deck_id,for_vending)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                            (inv["scryfall_id"],inv["name"],inv["set_code"],inv["rarity"],inv["price"],owner,take,inv["scan_time"],source_finish,inv["collector_number"],inv["tcgplayer_id"],inv["location"] or "Free",deck_id),
                        )
                moved+=take; need-=take
        conn.commit()
        message=f"Assigned {moved} card(s) from the unassigned pool to this deck. Physical storage locations were preserved."
        if moved < requested:
            message += f" {requested-moved} still need unassigned copies matching the deck."
    except Exception as exc:
        conn.rollback(); message=f"Could not assign cards: {exc}"
    finally:
        conn.close()
    return redirect(url_for("deck_view",deck_id=deck_id,owner=owner,fuzzy="1" if fuzzy else "0",message=message))


@app.post("/decks/<int:deck_id>/move-inventory")
@admin_required
def move_inventory_to_deck(deck_id: int):
    """Move a physical copy into this deck; supports form redirects and AJAX JSON."""
    wants_json = (
        request.headers.get("X-Requested-With", "").strip().lower() == "xmlhttprequest"
        or request.accept_mimetypes.best == "application/json"
    )
    fuzzy = str(request.form.get("fuzzy") or "0").strip().lower() in {"1", "true", "yes", "on"}

    def respond(message: str, *, success: bool = False, status_code: int = 200, destination: str = "deck"):
        if wants_json:
            return jsonify({"success": success, "message": message}), status_code
        if destination == "decks":
            return redirect(url_for("decks_page", message=message))
        return redirect(url_for(
            "deck_view", deck_id=deck_id,
            fuzzy="1" if fuzzy else "0", message=message
        ))

    if not _can_manage_deck(deck_id):
        return respond(
            "You can only change decks assigned to collections you manage.",
            status_code=403,
            destination="decks",
        )
    try:
        inventory_id = int(request.form.get("inventory_id") or 0)
        quantity = max(1, int(request.form.get("quantity") or 1))
        deck_card_id_raw = str(request.form.get("deck_card_id") or "").strip()
        deck_card_id = int(deck_card_id_raw) if deck_card_id_raw else None
    except (TypeError, ValueError):
        return respond("Choose a valid inventory copy, deck card, and quantity.", status_code=400)
    if not _can_manage_inventory_row(inventory_id):
        return respond(
            "You can only move cards in collections you manage.",
            status_code=403,
        )

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_deck_lifecycle import move_inventory_to_deck as pg_move_inventory_to_deck

        conn = connect_app_database()
        success = False
        status_code = 400
        try:
            result = pg_move_inventory_to_deck(
                conn, deck_id, inventory_id, quantity,
                fuzzy=fuzzy, deck_card_id=deck_card_id,
            )
            if result["status"] == "moved":
                conn.commit()
                success = True
                status_code = 200
                message = (
                    f"Moved {result['quantity']} {result['card_name']} copy/copies "
                    f"into {result['deck_name']}. The previous decklist requirement "
                    f"remains; {result['previous_deck_name']} will now show the copy "
                    "as allocated elsewhere."
                )
                if result["printing_updated"]:
                    message += " The deck entry artwork/printing was updated to the copy you selected."
                if result["any_printing"]:
                    message += " Its generic basic-land requirement still accepts any art/printing."
            else:
                conn.rollback()
                messages = {
                    "not_found": "The deck or inventory copy no longer exists.",
                    "wrong_owner": "Cards owned by another person cannot be moved into this deck automatically.",
                    "already_assigned": "That copy is already assigned to this deck.",
                    "insufficient_quantity": f"Only {result.get('available', 0)} copy/copies remain in that inventory row.",
                    "no_matching_requirement": "That inventory copy does not match a card required by this deck.",
                    "invalid_quantity": "Choose a valid inventory copy and quantity.",
                }
                message = messages.get(result["status"], "Could not move card.")
        except Exception:
            conn.rollback()
            app.logger.exception("PostgreSQL inventory-to-deck move failed")
            message = "Could not move card because of a server error."
            status_code = 500
        finally:
            conn.close()
        return respond(message, success=success, status_code=status_code)

    conn = connect_inventory()
    success = False
    status_code = 400
    try:
        conn.execute("BEGIN IMMEDIATE")
        deck = conn.execute("SELECT id,name,person_name FROM decklists WHERE id=?", (deck_id,)).fetchone()
        source = conn.execute(
            """SELECT i.*,cm.oracle_id AS oracle_id FROM inventory i
               LEFT JOIN card_metadata cm ON cm.scryfall_id=i.scryfall_id WHERE i.id=?""",
            (inventory_id,),
        ).fetchone()
        if not deck or not source:
            raise ValueError("The deck or inventory copy no longer exists.")
        deck_owner = str(deck["person_name"] or "Jonathan").strip()
        source_owner = str(source["owner"] or "").strip()
        if source_owner.casefold() != deck_owner.casefold():
            raise ValueError("Cards owned by another person cannot be moved into this deck automatically.")
        requirements = conn.execute(
            """SELECT dc.*,cm.oracle_id AS card_oracle_id FROM deck_cards dc
               LEFT JOIN card_metadata cm ON cm.scryfall_id=dc.scryfall_id
               WHERE dc.deck_id=? ORDER BY dc.id""",
            (deck_id,),
        ).fetchall()
        matching_requirements = [card for card in requirements if _deck_inventory_matches(card, source, fuzzy=fuzzy)]
        if not matching_requirements:
            raise ValueError("That inventory copy does not match a card required by this deck.")
        if deck_card_id is not None:
            target_requirement = next(
                (card for card in matching_requirements if int(card["id"]) == deck_card_id),
                None,
            )
            if target_requirement is None:
                raise ValueError("That inventory copy does not match the selected deck card.")
        else:
            # Backward compatibility for clients that do not send a target card ID.
            target_requirement = next(
                (card for card in matching_requirements if not _deck_inventory_matches(card, source, fuzzy=False)),
                matching_requirements[0],
            )
        previous_deck_id = source["deck_id"]
        if previous_deck_id is not None and int(previous_deck_id) == deck_id:
            raise ValueError("That copy is already assigned to this deck.")
        source_quantity = max(0, int(source["quantity"] or 0))
        if quantity > source_quantity:
            raise ValueError(f"Only {source_quantity} copy/copies remain in that inventory row.")

        if quantity == source_quantity:
            conn.execute("UPDATE inventory SET deck_id=?,for_vending=0 WHERE id=?", (deck_id, inventory_id))
        else:
            conn.execute("UPDATE inventory SET quantity=quantity-? WHERE id=?", (quantity, inventory_id))
            conn.execute(
                """INSERT INTO inventory
                   (scryfall_id,name,set_code,rarity,price,owner,quantity,scan_time,finish,
                    collector_number,tcgplayer_id,location,deck_id,for_vending)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                (source["scryfall_id"],source["name"],source["set_code"],source["rarity"],source["price"],
                 source_owner,quantity,source["scan_time"],normalize_finish(source["finish"]),
                 source["collector_number"],source["tcgplayer_id"],source["location"] or "Free",deck_id),
            )
        printing_updated = False
        selected_sid = str(source["scryfall_id"] or "").strip()
        required_sid = str(target_requirement["scryfall_id"] or "").strip()
        printing_changed = bool(
            (selected_sid and selected_sid != required_sid)
            or (source["set_code"] and str(source["set_code"]).casefold() != str(target_requirement["set_code"] or "").casefold())
            or (source["collector_number"] and str(source["collector_number"]) != str(target_requirement["collector_number"] or ""))
            or normalize_finish(source["finish"]) != normalize_finish(target_requirement["finish"])
        )
        if (fuzzy or bool(target_requirement["any_printing"])) and printing_changed and (source["scryfall_id"] or source["set_code"] or source["collector_number"]):
            conn.execute(
                """UPDATE deck_cards SET name=?,scryfall_id=COALESCE(?,scryfall_id),
                   set_code=COALESCE(?,set_code),collector_number=COALESCE(?,collector_number),
                   finish=?,tcgplayer_id=COALESCE(?,tcgplayer_id)
                   WHERE id=? AND deck_id=?""",
                (source["name"], source["scryfall_id"], source["set_code"], source["collector_number"],
                 normalize_finish(source["finish"]), source["tcgplayer_id"], target_requirement["id"], deck_id),
            )
            printing_updated = True
        conn.execute("UPDATE decklists SET updated_at=? WHERE id=?", (datetime.now(timezone.utc).isoformat(), deck_id))
        conn.commit()
        previous_name = "the free pool"
        if previous_deck_id is not None:
            previous = conn.execute("SELECT name FROM decklists WHERE id=?", (previous_deck_id,)).fetchone()
            previous_name = previous["name"] if previous else "another deck"
        message = f"Moved {quantity} {source['name']} copy/copies into {deck['name']}. The previous decklist requirement remains; {previous_name} will now show the copy as allocated elsewhere."
        if printing_updated:
            message += " The deck entry artwork/printing was updated to the copy you selected."
        if bool(target_requirement["any_printing"]):
            message += " Its generic basic-land requirement still accepts any art/printing."
        success = True
        status_code = 200
    except ValueError as exc:
        conn.rollback()
        app.logger.warning("Inventory-to-deck move validation failed: %s", exc)
        message = "Could not move card due to invalid input."
    except Exception:
        conn.rollback()
        app.logger.exception("SQLite inventory-to-deck move failed")
        message = "Could not move card because of a server error."
        status_code = 500
    finally:
        conn.close()
    return respond(message, success=success, status_code=status_code)

@app.get("/decks/<int:deck_id>/missing.csv")
def deck_missing_csv(deck_id:int):
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database

        conn = connect_app_database()
        try:
            deck = conn.execute(
                "SELECT person_name FROM app.decklists WHERE id=? AND game_id='mtg'",
                (deck_id,),
            ).fetchone()
        finally:
            conn.close()
    else:
        conn=connect_inventory()
        deck=conn.execute("SELECT person_name FROM decklists WHERE id=?",(deck_id,)).fetchone()
        conn.close()
    if not deck:
        return redirect(url_for("decks_page",message="Deck not found."))
    if not _can_access_deck(deck_id):
        return redirect(url_for("decks_page", message="You do not have access to this deck."))
    owner=str(deck["person_name"] or "Jonathan").strip()
    fuzzy=request.args.get("fuzzy","0").strip().lower() in {"1","true","yes","on"}
    comparison,_=deck_comparison(deck_id,owner,fuzzy=fuzzy)
    out=io.StringIO(newline=""); w=csv.writer(out); w.writerow(["name","missing","required","owned","set_code","collector_number"])
    for c in comparison:
        if c["missing"]: w.writerow([c["name"],c["missing"],c["required"],c["owned"],c.get("set_code") or "",c.get("collector_number") or ""])
    return send_file(io.BytesIO(out.getvalue().encode()),mimetype="text/csv",as_attachment=True,download_name=f"deck_{deck_id}_missing.csv")


def refresh_scryfall_metadata(
    scryfall_id: str,
    conn: sqlite3.Connection | None = None,
) -> bool:
    sid = str(scryfall_id or "").strip()
    if not _looks_like_uuid(sid):
        return False
    try:
        response = requests.get(
            f"https://api.scryfall.com/cards/{sid}",
            headers={"User-Agent": SCRYFALL_USER_AGENT, "Accept": "application/json"},
            timeout=SCRYFALL_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            return False

        if DATABASE_BACKEND == "postgres":
            from postgres.postgres_app_db import connect_app_database
            from postgres.postgres_scryfall_metadata import save_provider_printing_metadata

            own_conn = conn is None
            pg_conn = connect_app_database() if own_conn else conn
            try:
                save_provider_printing_metadata(pg_conn, sid, data)
                if own_conn:
                    pg_conn.commit()
                return True
            except Exception:
                if own_conn:
                    pg_conn.rollback()
                raise
            finally:
                if own_conn:
                    pg_conn.close()

        if conn is None:
            raise ValueError("A SQLite inventory connection is required for metadata refresh.")
        _upsert_card_metadata(conn, sid, data)
        tcg_id = _normalize_tcgplayer_id(data.get("tcgplayer_id"))
        finishes = data.get("finishes") if isinstance(data.get("finishes"), list) else []
        conn.execute(
            "INSERT OR REPLACE INTO card_price_mapping(scryfall_id,tcgplayer_id,finishes_json,card_name,set_code,collector_number,resolved_at) VALUES(?,?,?,?,?,?,?)",
            (sid, tcg_id, json.dumps(finishes, separators=(",",":")), data.get("name"), data.get("set"), data.get("collector_number"), datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        return True
    except Exception as exc:
        app.logger.warning("Metadata refresh failed for %s: %s", sid, exc)
        return False

def get_scryfall_bulk_meta() -> dict[str, Any]:
    if not SCRYFALL_BULK_META_FILE.exists(): return {}
    try: return json.loads(SCRYFALL_BULK_META_FILE.read_text(encoding="utf-8"))
    except (OSError,json.JSONDecodeError): return {}


def get_scryfall_catalog_meta() -> dict[str, Any]:
    """Read the latest automatic printing/hash/Tagger sync status."""
    try:
        payload = json.loads(SCRYFALL_CATALOG_META_FILE.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def get_scryfall_bulk_manifest() -> dict[str, Any]:
    response=requests.get("https://api.scryfall.com/bulk-data",headers={"User-Agent":SCRYFALL_USER_AGENT,"Accept":"application/json"},timeout=SCRYFALL_TIMEOUT)
    response.raise_for_status(); payload=response.json()
    for item in payload.get("data",[]):
        if item.get("type")=="default_cards": return item
    raise RuntimeError("Scryfall bulk-data manifest did not contain default_cards.")


def refresh_scryfall_bulk_metadata(force: bool = False) -> dict[str, Any]:
    manifest = get_scryfall_bulk_manifest()
    remote_version = str(manifest.get("updated_at") or "").strip()
    cached = get_scryfall_bulk_meta()
    if not force and remote_version and cached.get("updated_at") == remote_version:
        return {
            "success": True, "skipped": True, "updated": 0,
            "needed": 0, "found": 0, "updated_at": remote_version,
        }

    postgres_mode = DATABASE_BACKEND == "postgres"
    if postgres_mode:
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_scryfall_metadata import fetch_owned_scryfall_ids

        conn = connect_app_database()
        try:
            needed = set(fetch_owned_scryfall_ids(conn))
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        try:
            needed = {
                str(row[0]).strip()
                for row in conn.execute(
                    "SELECT DISTINCT scryfall_id FROM inventory "
                    "WHERE scryfall_id IS NOT NULL AND TRIM(scryfall_id)<>''"
                ).fetchall()
            }
        finally:
            conn.close()

    if not needed:
        return {
            "success": True, "skipped": False, "updated": 0,
            "needed": 0, "found": 0, "updated_at": remote_version,
        }

    uri = manifest.get("jsonl_download_uri") or manifest.get("download_uri")
    if not uri:
        raise RuntimeError("Scryfall bulk manifest has no download URI for default_cards.")

    import tempfile
    from scryfall_updater import iter_bulk_records

    if not str(uri).startswith("https://"):
        raise RuntimeError("Scryfall bulk-data download URI must use HTTPS.")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp_handle = tempfile.NamedTemporaryFile(
        prefix="scryfall-default-cards-",
        suffix=".jsonl.gz",
        dir=DATA_DIR,
        delete=False,
    )
    temp_path = Path(temp_handle.name)
    found = 0
    pg_conn = None
    sqlite_conn = None
    try:
        with temp_handle:
            with requests.get(
                uri,
                headers={"User-Agent": SCRYFALL_USER_AGENT, "Accept": "application/json"},
                timeout=SCRYFALL_BULK_TIMEOUT,
                stream=True,
            ) as response:
                response.raise_for_status()
                for chunk in response.iter_content(1024 * 1024):
                    if chunk:
                        temp_handle.write(chunk)

        if temp_path.stat().st_size < 2:
            raise RuntimeError("Scryfall Default Cards bulk download was empty.")

        if postgres_mode:
            from postgres.postgres_app_db import connect_app_database
            from postgres.postgres_scryfall_metadata import save_provider_printing_metadata

            pg_conn = connect_app_database()
        else:
            sqlite_conn = connect_inventory()

        for card in iter_bulk_records(temp_path):
            sid = str(card.get("id") or "").strip()
            if sid not in needed:
                continue

            if postgres_mode:
                save_provider_printing_metadata(pg_conn, sid, card)
            else:
                _upsert_card_metadata(sqlite_conn, sid, card)
                tcg_id = _normalize_tcgplayer_id(card.get("tcgplayer_id"))
                finishes = card.get("finishes") if isinstance(card.get("finishes"), list) else []
                sqlite_conn.execute(
                    "INSERT OR REPLACE INTO card_price_mapping"
                    "(scryfall_id,tcgplayer_id,finishes_json,card_name,set_code,collector_number,resolved_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        sid, tcg_id, json.dumps(finishes, separators=(",", ":")),
                        card.get("name"), card.get("set"), card.get("collector_number"),
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )

            found += 1
            if found >= len(needed):
                break

        if postgres_mode:
            pg_conn.commit()
        else:
            sqlite_conn.commit()

        sync_meta = {
            "updated_at": remote_version,
            "synced_at": datetime.now(timezone.utc).isoformat(),
            "needed": len(needed),
            "found": found,
            "bulk_name": manifest.get("name"),
        }
        SCRYFALL_BULK_META_FILE.write_text(
            json.dumps(sync_meta, indent=2), encoding="utf-8"
        )
        return {
            "success": True, "skipped": False, "updated": found,
            "needed": len(needed), "found": found, "updated_at": remote_version,
        }
    except Exception:
        if pg_conn is not None:
            pg_conn.rollback()
        if sqlite_conn is not None:
            sqlite_conn.rollback()
        raise
    finally:
        if pg_conn is not None:
            pg_conn.close()
        if sqlite_conn is not None:
            sqlite_conn.close()
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass

@app.post("/admin/refresh_scryfall_bulk")
@admin_required
def admin_refresh_scryfall_bulk():
    try:
        result=refresh_scryfall_bulk_metadata(force=True)
        return redirect(url_for("admin_page",message=f"Scryfall metadata refreshed: {result.get('found',0)} of {result.get('needed',0)} owned printings updated."))
    except Exception as exc:
        return redirect(url_for("admin_page",message=f"Scryfall bulk refresh failed: {exc}"))


@app.get("/api/card-rulings/<scryfall_id>")
@admin_required
def api_card_rulings(scryfall_id: str):
    """Return locally cached Scryfall rulings, refreshing the cache at most every 30 days."""
    sid = str(scryfall_id or "").strip()
    if not _looks_like_uuid(sid):
        return jsonify({"success": False, "error": "Invalid Scryfall card ID."}), 400

    postgres_mode = DATABASE_BACKEND == "postgres"
    if postgres_mode:
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_card_rulings import fetch_cached_rulings, save_cached_rulings

        conn = connect_app_database()
    else:
        conn = connect_inventory()

    try:
        if postgres_mode:
            cached_row = fetch_cached_rulings(conn, sid)
        else:
            cached_row = conn.execute(
                "SELECT rulings_json, fetched_at FROM card_rulings_cache WHERE scryfall_id = ?",
                (sid,),
            ).fetchone()
        rulings: list[dict[str, str]] = []
        fetched_at = ""
        cache_usable = False
        cache_stale = True

        if cached_row:
            fetched_at = str(cached_row["fetched_at"] or "")
            try:
                cached_payload = json.loads(cached_row["rulings_json"] or "[]")
                if isinstance(cached_payload, list):
                    rulings = [item for item in cached_payload if isinstance(item, dict)]
                    cache_usable = True
            except (TypeError, json.JSONDecodeError):
                cache_usable = False

            try:
                cached_time = datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
                if cached_time.tzinfo is None:
                    cached_time = cached_time.replace(tzinfo=timezone.utc)
                cache_stale = (
                    datetime.now(timezone.utc) - cached_time.astimezone(timezone.utc)
                ) >= timedelta(days=30)
            except (TypeError, ValueError):
                cache_stale = True

        refreshed = False
        if not cache_usable or cache_stale:
            try:
                response = requests.get(
                    f"https://api.scryfall.com/cards/{sid}/rulings",
                    headers={"User-Agent": SCRYFALL_USER_AGENT, "Accept": "application/json"},
                    timeout=SCRYFALL_TIMEOUT,
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                    raise ValueError("Scryfall returned an unexpected rulings response.")

                normalized: list[dict[str, str]] = []
                for item in payload["data"]:
                    if not isinstance(item, dict):
                        continue
                    comment = str(item.get("comment") or "").strip()
                    if not comment:
                        continue
                    normalized.append({
                        "published_at": str(item.get("published_at") or "").strip()[:10],
                        "source": str(item.get("source") or "unknown").strip().lower(),
                        "comment": comment,
                    })
                normalized.sort(key=lambda item: item["published_at"], reverse=True)

                fetched_at_value = datetime.now(timezone.utc)
                fetched_at = fetched_at_value.isoformat()

                if postgres_mode:
                    save_cached_rulings(
                        conn, sid, normalized, fetched_at_value
                    )
                else:
                    conn.execute(
                        """INSERT INTO card_rulings_cache
                           (scryfall_id, rulings_json, fetched_at)
                           VALUES (?, ?, ?)
                           ON CONFLICT(scryfall_id) DO UPDATE SET
                               rulings_json=excluded.rulings_json,
                               fetched_at=excluded.fetched_at""",
                        (sid, json.dumps(normalized, ensure_ascii=False), fetched_at),
                    )
                conn.commit()
                rulings = normalized
                cache_usable = True
                cache_stale = False
                refreshed = True
            except Exception as exc:
                app.logger.warning("Scryfall rulings lookup failed for %s: %s", sid, exc)
                if not cache_usable:
                    return jsonify({
                        "success": False,
                        "error": "Could not retrieve rulings from Scryfall. Please try again.",
                    }), 502

        return jsonify({
            "success": True,
            "rulings": rulings,
            "fetched_at": fetched_at,
            "cached": not refreshed,
            "stale": cache_stale,
            "warning": "Showing saved rulings; refreshing from Scryfall failed." if cache_stale else "",
        })
    finally:
        conn.close()


@app.get("/api/card-info/<scryfall_id>")
@admin_required
def api_card_info(scryfall_id: str):
    sid = scryfall_id.strip()

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_card_info import fetch_card_info

        conn = connect_app_database()
        try:
            card = fetch_card_info(conn, sid)
        finally:
            conn.close()

        if card is None:
            return jsonify({
                "success": False,
                "error": "No cached Scryfall metadata for this card. Use Admin → Download/Refresh Scryfall Bulk Metadata.",
            }), 404

        return jsonify({"success": True, "card": card})

    conn = connect_inventory()
    try:
        row = conn.execute(
            """SELECT scryfall_id,name,type_line,colors_text,mana_value,mana_cost,
                      oracle_text,oracle_id,legalities_json,updated_at
               FROM card_metadata WHERE scryfall_id=?""",
            (sid,),
        ).fetchone()
        if not row:
            return jsonify({
                "success": False,
                "error": "No cached Scryfall metadata for this card. Use Admin → Download/Refresh Scryfall Bulk Metadata.",
            }), 404

        art_tags: list[str] = []
        oracle_tags: list[str] = []
        try:
            # Tag data is deliberately loaded only when a user opens card details,
            # never while the inventory page is building its card grid/list.
            conn.execute("ATTACH DATABASE ? AS art_db", (str(DB_ART),))
            art_tags = [
                item[0] for item in conn.execute(
                    """SELECT DISTINCT st.label
                       FROM art_db.card_art_faces af
                       JOIN art_db.art_tag_assignments ata
                         ON ata.illustration_id = af.illustration_id
                       JOIN art_db.scryfall_tags st
                         ON st.id = ata.tag_id AND st.tag_type = 'art'
                       WHERE af.scryfall_id = ?
                       ORDER BY st.label COLLATE NOCASE
                       LIMIT 100""",
                    (sid,),
                ).fetchall()
            ]
            if row["oracle_id"]:
                oracle_tags = [
                    item[0] for item in conn.execute(
                        """SELECT DISTINCT st.label
                           FROM art_db.oracle_tag_assignments ota
                           JOIN art_db.scryfall_tags st
                             ON st.id = ota.tag_id AND st.tag_type = 'oracle'
                           WHERE ota.oracle_id = ?
                           ORDER BY st.label COLLATE NOCASE
                           LIMIT 100""",
                        (row["oracle_id"],),
                    ).fetchall()
                ]
        except (OSError, sqlite3.Error) as exc:
            app.logger.warning("Could not load Scryfall tags for %s: %s", sid, exc)
        try:
            legalities = json.loads(row["legalities_json"] or "{}")
        except json.JSONDecodeError:
            legalities = {}
        return jsonify({
            "success": True,
            "card": {
                "scryfall_id": row["scryfall_id"],
                "name": row["name"],
                "type_line": row["type_line"],
                "colors": row["colors_text"] or "",
                "mana_value": row["mana_value"],
                "mana_cost": row["mana_cost"],
                "oracle_text": row["oracle_text"] or "",
                "oracle_id": row["oracle_id"],
                "legalities": legalities,
                "art_tags": art_tags,
                "oracle_tags": oracle_tags,
                "updated_at": row["updated_at"],
            },
        })
    finally:
        conn.close()


@app.post("/admin/enrich_metadata")
@admin_required
def enrich_metadata():
    try:
        limit = max(1, min(1000, int(request.form.get("limit") or 500)))
    except (TypeError, ValueError):
        limit = 500

    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_scryfall_metadata import fetch_missing_scryfall_ids

        allowed_owners = (
            None if is_superadmin_user(current_user())
            else _accessible_person_names(current_user())
        )
        conn = connect_app_database()
        try:
            ids = fetch_missing_scryfall_ids(
                conn, limit, owners=allowed_owners
            )
        finally:
            conn.close()

        ok = 0
        for sid in ids:
            if refresh_scryfall_metadata(sid):
                ok += 1
            time.sleep(0.12)
    else:
        conn = connect_inventory()
        allowed_owners = (
            None if is_superadmin_user(current_user())
            else _accessible_person_names(current_user())
        )
        owner_sql = ""
        params = [limit]
        if allowed_owners is not None:
            if not allowed_owners:
                owner_sql = " AND 1=0"
            else:
                owner_marks = ", ".join("?" for _ in allowed_owners)
                owner_sql = (
                    f" AND lower(COALESCE(owner, 'Me')) IN ({owner_marks})"
                )
                params = [*sorted(name.casefold() for name in allowed_owners), limit]
                # SQL placeholders for collection names precede LIMIT.
        ids = [
            row[0] for row in conn.execute(
                "SELECT DISTINCT scryfall_id FROM inventory "
                "WHERE scryfall_id IS NOT NULL AND scryfall_id != '' "
                "AND scryfall_id NOT IN (SELECT scryfall_id FROM card_metadata) "
                + owner_sql + " LIMIT ?",
                tuple(params),
            ).fetchall()
        ]
        conn.close()
        ok = 0
        for sid in ids:
            item_conn = connect_inventory()
            if refresh_scryfall_metadata(sid, item_conn):
                ok += 1
            item_conn.close()
            time.sleep(0.12)

    return redirect(url_for(
        "admin_page",
        message=f"Metadata enrichment finished: {ok} of {len(ids)} cards updated.",
    ))

@app.post("/decks/<int:deck_id>/delete")
@admin_required
def delete_deck(deck_id: int):
    if not _can_manage_deck(deck_id):
        return redirect(url_for("decks_page", message="You can only change decks assigned to collections you manage."))
    delete_inventory = str(request.form.get("delete_inventory") or "").strip().lower() in {"1", "true", "yes", "on"}
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_deck_lifecycle import delete_deck as pg_delete_deck

        conn = connect_app_database()
        try:
            result = pg_delete_deck(
                conn, deck_id, delete_inventory=delete_inventory
            )
            if result["status"] == "deleted":
                conn.commit()
                if result.get("cover_filename"):
                    _remove_deck_cover_file(result["cover_filename"])
                affected_qty = int(result.get("inventory_quantity", 0))
                if delete_inventory:
                    message = (
                        f"Deck deleted. Permanently removed {affected_qty} assigned "
                        "inventory copies from your collection."
                    )
                else:
                    message = (
                        f"Deck deleted. Unassigned {affected_qty} inventory copies; "
                        "physical storage locations were preserved."
                    )
                return redirect(url_for("decks_page", message=message))
            conn.rollback()
            return redirect(url_for("decks_page", message="Deck not found."))
        except Exception as exc:
            conn.rollback()
            app.logger.exception("PostgreSQL deck deletion failed")
            return redirect(url_for("decks_page", message=f"Could not delete deck: {exc}"))
        finally:
            conn.close()

    conn = connect_inventory()
    try:
        conn.execute("BEGIN IMMEDIATE")
        deck = conn.execute("SELECT id,name,cover_filename FROM decklists WHERE id=?", (deck_id,)).fetchone()
        if not deck:
            conn.rollback()
            return redirect(url_for("decks_page", message="Deck not found."))
        rows = conn.execute("SELECT id,quantity FROM inventory WHERE deck_id=?", (deck_id,)).fetchall()
        inventory_qty = sum(max(0, int(row["quantity"] or 0)) for row in rows)
        if delete_inventory:
            # Only physical rows allocated to this deck are removed. Free-pool
            # copies and allocations belonging to other decks are untouched.
            conn.execute("DELETE FROM inventory WHERE deck_id=?", (deck_id,))
        else:
            # Default behavior preserves copies and their physical metadata.
            conn.execute("UPDATE inventory SET deck_id=NULL WHERE deck_id=?", (deck_id,))
        conn.execute("DELETE FROM deck_cards WHERE deck_id=?", (deck_id,))
        cur = conn.execute("DELETE FROM decklists WHERE id=?", (deck_id,))
        conn.commit()
        if cur.rowcount and deck["cover_filename"]:
            _remove_deck_cover_file(deck["cover_filename"])
        if not cur.rowcount:
            message = "Deck not found."
        elif delete_inventory:
            message = f"Deck deleted. Permanently removed {inventory_qty} assigned inventory copies from your collection."
        else:
            message = f"Deck deleted. Unassigned {inventory_qty} inventory copies; physical storage locations were preserved."
        return redirect(url_for("decks_page", message=message))
    except Exception as exc:
        conn.rollback()
        return redirect(url_for("decks_page", message=f"Could not delete deck: {exc}"))
    finally:
        conn.close()


@app.get("/vending/export.csv")
@vendor_or_admin_required
def vending_export_csv():
    owner=str(request.args.get("owner") or "").strip()
    q=str(request.args.get("q") or "").strip()
    try:
        min_value=max(0.0,float(request.args.get("min_value") or 0))
    except ValueError:
        min_value=0.0
    direction = "asc" if request.args.get("price_order") == "low" else "desc"
    inventory,*_=inventory_rows(q,owner,"","price",direction,"","","","yes")
    inventory=[i for i in inventory if i["calculated_total_value"]>=min_value] if min_value else inventory
    out=io.StringIO(newline="")
    w=csv.writer(out)
    w.writerow(["name","set_code","collector_number","rarity","finish","owner","quantity","location","unit_price","total_value","tcgplayer_id"])
    for i in inventory:
        w.writerow([i["name"],i.get("set_code") or "",i.get("collector_number") or "",i.get("rarity") or "",i.get("finish") or "",i.get("owner") or "",i.get("quantity") or 0,i.get("location") or "Free",f"{i.get('calculated_unit_price',0):.2f}",f"{i.get('calculated_total_value',0):.2f}",i.get("tcgplayer_id") or ""])
    return send_file(io.BytesIO(out.getvalue().encode("utf-8")),mimetype="text/csv",as_attachment=True,download_name="mtg_vending_inventory.csv")


VENDING_PAGE_SIZE = 200


@app.get("/vending")
@vendor_or_admin_required
def vending_view():
    # Vending is a shared sale-eligible view across owners by default. The owner
    # filter remains available when an admin/vendor wants to narrow the list.
    owner = str(request.args.get("owner") or "").strip()
    q=str(request.args.get("q") or "").strip()
    try: min_value=max(0.0,float(request.args.get("min_value") or 0))
    except ValueError: min_value=0.0
    price_order = "low" if request.args.get("price_order") == "low" else "high"
    try: page = max(1, int(request.args.get("page") or 1))
    except ValueError: page = 1

    # Vending eligibility is independent of physical location and deck assignment.
    autocomplete_rows,*_=inventory_rows("",owner,"","price","desc","","","","yes")
    search_index=build_inventory_search_index(autocomplete_rows)

    direction = "asc" if price_order == "low" else "desc"
    inventory,*_=inventory_rows(q,owner,"","price",direction,"","","","yes")
    inventory=[i for i in inventory if i["calculated_total_value"]>=min_value] if min_value else inventory
    if DATABASE_BACKEND == "postgres":
        from postgres.postgres_app_db import connect_app_database
        from postgres.postgres_inventory import fetch_inventory_page_options

        conn = connect_app_database()
        try:
            owners, decks, _, _, locations = fetch_inventory_page_options(conn)
            deck_held_rows = conn.execute(
                "SELECT scryfall_id, COALESCE(owner,'Me') AS owner, "
                "COALESCE(NULLIF(finish,''),'normal') AS finish, "
                "SUM(COALESCE(quantity,1)) AS qty FROM app.inventory "
                "WHERE game_id='mtg' AND deck_id IS NOT NULL GROUP BY 1,2,3"
            ).fetchall()
        finally:
            conn.close()
    else:
        conn = connect_inventory()
        try:
            deck_held_rows = conn.execute(
                "SELECT scryfall_id, COALESCE(owner,'Me') AS owner, "
                "COALESCE(NULLIF(finish,''),'normal') AS finish, "
                "SUM(COALESCE(quantity,1)) AS qty FROM inventory "
                "WHERE deck_id IS NOT NULL GROUP BY 1,2,3"
            ).fetchall()
            owners = active_people(conn)
            decks = conn.execute(
                "SELECT id,name FROM decklists ORDER BY name COLLATE NOCASE"
            ).fetchall()
            locations = [
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT COALESCE(location,'Free') "
                    "FROM inventory "
                    "ORDER BY COALESCE(location,'Free') COLLATE NOCASE"
                ).fetchall()
            ]
        finally:
            conn.close()

    # Deck-held copies are separate inventory rows that are never sale-eligible.
    # Expose only their count, for printings already listed here.
    deck_held: dict[tuple[str, str, str], int] = {}
    for row in deck_held_rows:
        if row["scryfall_id"]:
            key = (row["scryfall_id"], row["owner"], normalize_finish(row["finish"]))
            deck_held[key] = deck_held.get(key, 0) + int(row["qty"] or 0)
    listed_keys = set()
    for item in inventory:
        key = (item.get("scryfall_id"), item.get("owner"), item["finish"])
        item["deck_held_quantity"] = deck_held.get(key, 0)
        listed_keys.add(key)
    vending_summary = {
        "copies": sum(item["quantity"] for item in inventory),
        "list_value": sum(item["calculated_total_value"] for item in inventory),
        "deck_held": sum(deck_held.get(key, 0) for key in listed_keys),
    }
    # Totals above cover every match; only the card grid is split into pages.
    result_count = len(inventory)
    page_count = max(1, (result_count + VENDING_PAGE_SIZE - 1) // VENDING_PAGE_SIZE)
    page = min(page, page_count)
    inventory = inventory[(page - 1) * VENDING_PAGE_SIZE:page * VENDING_PAGE_SIZE]
    return render_template("vending.html",inventory=inventory,owners=owners,decks=decks,locations=locations,admin_user=current_admin(),selected_owner=owner,search=q,min_value=min_value,price_order=price_order,page=page,page_count=page_count,page_size=VENDING_PAGE_SIZE,result_count=result_count,inventory_search_index=search_index,vending_summary=vending_summary)


@app.get("/vending/labels")
@vendor_or_admin_required
def vending_labels():
    """Render a printer-friendly label sheet for rows explicitly marked for vending."""
    raw_ids = str(request.args.get("ids") or "")
    ordered_ids=[]
    seen=set()
    for token in raw_ids.split(","):
        token=token.strip()
        if not token.isdigit():
            continue
        item_id=int(token)
        if item_id>0 and item_id not in seen:
            seen.add(item_id); ordered_ids.append(item_id)
    if not ordered_ids:
        return redirect(url_for("vending_view"))

    template = str(request.args.get("template") or "5160").strip()
    if template not in {"5160","5164"}:
        template="5160"
    repeat_mode = str(request.args.get("repeat") or "one").strip().lower()
    if repeat_mode not in {"one","qty"}:
        repeat_mode="one"
    try:
        start_label=max(1, min(30 if template=="5160" else 6, int(request.args.get("start") or 1)))
    except ValueError:
        start_label=1

    inventory, *_ = inventory_rows("", "", "", "price", "desc", "", "", "", "yes")
    by_id={int(i["id"]): i for i in inventory}
    labels=[]
    skipped=[]
    for item_id in ordered_ids:
        item=by_id.get(item_id)
        if not item:
            skipped.append(item_id); continue
        count=item["quantity"] if repeat_mode=="qty" else 1
        count=max(1,min(int(count),100))
        for _ in range(count):
            labels.append({
                "name": item["name"],
                "set_code": item.get("set_code") or "",
                "collector_number": item.get("collector_number") or "",
                "finish": item.get("finish") or "normal",
                "owner": item.get("owner") or "",
                "price": float(item.get("calculated_unit_price") or 0),
                "quantity": int(item.get("quantity") or 0),
            })

    per_sheet=30 if template=="5160" else 6
    # Only the first sheet honors the user's starting position; following sheets are full.
    labels=[None]*(start_label-1)+labels
    sheets=[labels[i:i+per_sheet] for i in range(0,len(labels),per_sheet)]
    if not sheets: sheets=[[]]
    for sheet in sheets:
        sheet.extend([None]*(per_sheet-len(sheet)))

    return render_template("vending_labels.html", sheets=sheets, template=template, repeat_mode=repeat_mode, start_label=start_label, selected_count=len(ordered_ids), printed_label_count=sum(1 for x in labels if x is not None), skipped=skipped)


@app.post("/refresh_prices")
@admin_required
def refresh_prices():
    return jsonify({
        "success": False,
        "message": "Price refresh is handled by the updater container. Run `docker compose run --rm updater python price_updater.py --once` for an immediate sync.",
    }), 409


if REQUIRE_LOGIN and (not SESSION_SECRET or len(SESSION_SECRET) < 32 or SESSION_SECRET in {"change-this-session-secret", "replace-with-a-long-random-session-secret"}):
    raise RuntimeError("SECURITY: Set SESSION_SECRET to a random value of at least 32 characters before starting the public server.")
if not ADMIN_INITIAL_PASSWORD:
    app.logger.info("ADMIN_PASSWORD is empty. Existing admin users will be preserved; set it only for first-time bootstrap.")
if DATABASE_BACKEND == "sqlite":
    migrate_db()
    migrate_legacy_mfa_data()
else:
    app.logger.info(
        "PostgreSQL mode selected. SQLite startup migrations are disabled; "
        "the PostgreSQL pool and schema are initialized by the Gunicorn worker hook. "
        "Legacy application database routes remain blocked until migrated."
    )

if __name__ == "__main__":
    if DATABASE_BACKEND == "postgres":
        raise RuntimeError(
            "PostgreSQL mode requires Gunicorn so its post-fork worker hook "
            "can initialize the database pool."
        )
    app.run(
        debug=os.environ.get("FLASK_DEBUG", "0") == "1",
        host=os.environ.get("APP_HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "5000")),
    )
