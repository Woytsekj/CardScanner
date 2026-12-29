import cv2
import hashlib
import threading
import imagehash
from PIL import Image
import sqlite3
import json
import html
import os
import platform
import shutil
import sys
import importlib
import re
import numpy as np
import requests
import uuid
import traceback

OCR_DISABLED = os.environ.get("MTG_SCANNER_DISABLE_OCR", "0").strip().casefold() in {
    "1", "true", "yes", "on"
}
easyocr = None
torch = None
OCR_IMPORT_ERROR = None

if not OCR_DISABLED:
    try:
        easyocr = importlib.import_module("easyocr")
    except Exception as exc:
        OCR_IMPORT_ERROR = exc
        print(f"[OCR] EasyOCR is unavailable: {_safe_exception_message(exc)}")
    try:
        torch = importlib.import_module("torch")
    except Exception:
        torch = None
from datetime import datetime, timezone
from io import BytesIO
from urllib.parse import urlsplit
from thefuzz import process, fuzz
from scanner_tracking import card_name_aliases

# ----------------- Configuration -----------------
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# Source checkouts keep their historic data files beside scanner_engine.py.
# Packaged launchers (including the AppImage) can override this with a writable
# per-user directory so mutable data is never written into a read-only mount.
def _default_scanner_data_dir():
    """Return a writable per-user directory on Windows and the legacy Linux path."""
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA") or os.path.join(
            os.path.expanduser("~"), "AppData", "Local"
        )
        return os.path.join(local_app_data, "CardScanner")
    return SCRIPT_DIR


DATA_DIR = os.path.abspath(os.path.expanduser(
    os.environ.get("MTG_SCANNER_DATA_DIR") or _default_scanner_data_dir()
))
os.makedirs(DATA_DIR, exist_ok=True)


def _scanner_data_path(env_name: str, default_name: str) -> str:
    """Resolve a mutable scanner file below DATA_DIR unless explicitly absolute."""
    value = os.path.expanduser(str(os.environ.get(env_name, default_name) or default_name))
    return value if os.path.isabs(value) else os.path.join(DATA_DIR, value)


DB_NAME = os.path.join(DATA_DIR, "mtg_art_hashes.db")
INV_DB_NAME = os.path.join(DATA_DIR, "mtg_inventory.db")
PRICE_FILE = os.path.join(DATA_DIR, "tcg_prices.json")
VIDEO_SOURCE_RAW = os.environ.get("MTG_VIDEO_SOURCE", os.environ.get("VIDEO_SOURCE", "0"))
VIDEO_SOURCE = VIDEO_SOURCE_RAW.strip()
if VIDEO_SOURCE.isdigit():
    VIDEO_SOURCE = int(VIDEO_SOURCE)
SERVER_URL = os.environ.get("MTG_SERVER_URL", "").rstrip("/")
CF_ACCESS_CLIENT_ID = os.environ.get("MTG_CF_ACCESS_CLIENT_ID", "")
CF_ACCESS_CLIENT_SECRET = os.environ.get("MTG_CF_ACCESS_CLIENT_SECRET", "")
SCANNER_DEVICE = os.environ.get("MTG_SCANNER_DEVICE", "main-computer")
QUEUE_FILE = _scanner_data_path("MTG_SCAN_QUEUE", "scan_queue.jsonl")
REJECTED_QUEUE_FILE = _scanner_data_path(
    "MTG_SCAN_REJECTED_QUEUE", "scan_queue_rejected.jsonl"
)
REQUEST_TIMEOUT = float(os.environ.get("MTG_SCAN_TIMEOUT", "8"))
DATA_SYNC_ON_STARTUP = os.environ.get("MTG_SCANNER_SYNC_ON_STARTUP", "1").strip().lower() not in {"0", "false", "no", "off"}
DATA_SYNC_TIMEOUT = max(15, int(os.environ.get("MTG_SCANNER_SYNC_TIMEOUT", "120")))
_DATA_SYNC_LOCK = threading.Lock()

# Desktop account sessions reuse CardScanner's normal account/collection checks.
# The password is never persisted; only the signed Flask cookie and CSRF token
# are stored in a private local file.
_default_session_file = (
    os.path.join(DATA_DIR, "scanner_session.json")
    if os.name == "nt"
    else "~/.local/share/cardscanner-desktop/scanner_session.json"
)
SESSION_BASE_FILE = os.path.abspath(os.path.expanduser(
    os.environ.get("MTG_SCANNER_SESSION_FILE") or _default_session_file
))


def _normalize_server_url(value: str) -> str:
    """Validate and normalize a CardScanner server root URL."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if (
        parts.scheme.lower() not in {"http", "https"}
        or not parts.netloc
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Enter a full http:// or https:// CardScanner server URL without credentials or query parameters.")
    path = parts.path.rstrip("/")
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}"


def _session_file_for_server(server_url: str) -> str:
    """Keep each server's login cookie in a distinct private file."""
    if not server_url:
        return SESSION_BASE_FILE
    suffix = hashlib.sha256(server_url.encode("utf-8")).hexdigest()[:20]
    root, extension = os.path.splitext(SESSION_BASE_FILE)
    return f"{root}.{suffix}{extension or '.json'}"


SESSION_FILE = _session_file_for_server(SERVER_URL)
SERVER_SESSION = requests.Session()
SESSION_USERNAME = ""
SESSION_CSRF_TOKEN = ""
SESSION_AUTHENTICATED = False
DEBUG_MODE = os.environ.get("MTG_SCANNER_DEBUG", "0").strip().lower() in {"1", "true", "yes", "on"}
_DEBUG_CALLBACK = None
_DEBUG_HISTORY = []

# Debug output is event-based: arbitrary text, payloads and exception messages are
# never copied into terminal, history, or UI diagnostics.
_DEBUG_EVENT_LABELS = {
 "api.request_started":"API request started","api.request_failed":"API request failed","http.response":"HTTP response",
 "login.started":"Login started","login.csrf_marker":"Login page CSRF marker checked","login.failed":"Login failed",
 "mfa.failed":"Two-step sign-in failed","login.options_check":"Checking authenticated scanner options endpoint",
 "login.saved":"Login successful; per-server session saved with owner-only permissions",
 "session.check":"Checking saved session","session.unavailable":"No usable saved session cookie was found for this server",
 "session.validate":"Saved session cookie loaded; validating it against the server","session.failed":"Saved session validation failed",
 "server.selected":"Server selection requested","scan.saved":"Server confirmed scan save",
 "ocr.split_failed":"Split-face OCR failed","ocr.split_match_failed":"Split-face OCR matching failed",
 "ocr.split_result":"Split-face OCR completed","ocr.split_matched":"Split/Room face matched",
 "ocr.title_failed":"Title OCR failed","ocr.title_empty":"Title OCR returned no text",
 "ocr.title_result":"Title OCR completed","ocr.title_final":"Title OCR final result",

 "camera.opening":"Opening camera source","camera.open_failed":"Camera open failed","camera.no_frames":"Camera opened but returned no frames","camera.ready":"Camera ready",
 "debug.enabled":"Debug mode enabled","server.selection_requested":"Use Server clicked","server.selection_result":"Server selection result",
 "signin.dialog_submitted":"Sign-in dialog submitted","signin.submitted":"Sign-in submitted","signin.result":"Sign-in result",
 "background.started":"Background server task started","background.failed":"Background server task failed","background.result":"Background server task result",
 "shortcut.scan":"Scan shortcut activated","shortcut.save":"Save shortcut activated","shortcut.cancel":"Cancel shortcut activated","shortcut.finish":"Finish shortcut activated",
 "printing.search_crashed":"Printing search crashed","printing.search_started":"Printing search started","printing.query_completed":"Printing search query completed","printing.query_failed":"Printing search query failed","printing.search_completed":"Printing search completed","printing.no_candidates":"Printing search produced no candidates",
 "card_detection.state":"Card detection state changed","scan.no_outline":"Scan requested without a stable card outline","scan.captured":"Captured card frame",
 "printing.no_auto_match":"No printing auto-match","printing.candidate_selected":"Printing candidate selected","recognition.failed":"Background recognition failed",
}
_DEBUG_EVENT_FIELDS = {
 "api.request_started":{"method","endpoint"},"api.request_failed":{"method","endpoint","exception"},
 "http.response":{"stage","status","redirects"},"login.started":{"server"},"login.csrf_marker":{"present"},
 "login.failed":{"exception"},"mfa.failed":{"exception"},"login.options_check":set(),"login.saved":set(),
 "session.check":{"server"},"session.unavailable":set(),"session.validate":set(),"session.failed":{"exception"},
 "server.selected":{"server"},"scan.saved":{"duplicate"},
 "ocr.split_failed":{"direction","exception"},"ocr.split_match_failed":{"exception"},
 "ocr.split_result":{"direction","lines","score"},"ocr.split_matched":{"score"},
 "ocr.title_failed":{"exception"},"ocr.title_empty":{"width","height"},
 "ocr.title_result":{"width","height","score"},"ocr.title_final":{"score"},

 "camera.opening":set(),"camera.open_failed":set(),"camera.no_frames":set(),"camera.ready":{"width","height"},
 "debug.enabled":{"server","authenticated","camera_selected"},"server.selection_requested":{"server"},"server.selection_result":{"server","session_restored"},
 "signin.dialog_submitted":{"server"},"signin.submitted":{"server"},"signin.result":{"success","username_present","error_present"},
 "background.started":{"restore","sync","load_catalog"},"background.failed":{"exception"},"background.result":{"catalog_loaded","sync_success","downloaded_count","queued"},
 "shortcut.scan":set(),"shortcut.save":set(),"shortcut.cancel":set(),"shortcut.finish":set(),
 "printing.search_crashed":{"exception"},"printing.search_started":{"query_words","candidate_retained","query_count","set_hint","collector_hint"},
 "printing.query_completed":{"query_index","query_total","candidate_count"},"printing.query_failed":{"query_index","query_total","exception"},
 "printing.search_completed":{"candidate_count","scan_candidate_included","scan_hashes","art_hashes_scored"},"printing.no_candidates":set(),
 "card_detection.state":{"stable"},"scan.no_outline":set(),"scan.captured":{"width","height"},
 "printing.no_auto_match":{"ocr_available","ocr_name_available","set_guess_available","collector_guess_available"},
 "printing.candidate_selected":set(),"recognition.failed":set(),
}
_DEBUG_ENUM_VALUES = {
 "method":{"GET","HEAD","OPTIONS","POST","PUT","PATCH","DELETE"},
 "endpoint":{"/login","/login/mfa","/logout","/scanner/mobile/","/api/scanner/mobile/options","/<other>"},
 "stage":{"API request","GET /login","POST /login","GET /login/mfa","POST /login/mfa","GET /scanner/mobile/",
          "GET /api/scanner/mobile/options","GET /scanner/mobile/ (restore session)",
          "GET /api/scanner/mobile/options (restore session)"},
 "direction":{"front","back","left","right","unknown"},
}
_DEBUG_INTEGER_FIELDS={"status","redirects","width","height","lines","query_words","query_count","query_index","query_total","candidate_count","scan_hashes","art_hashes_scored","downloaded_count","queued"}
_DEBUG_BOOLEAN_FIELDS={"present","duplicate","authenticated","camera_selected","session_restored","success","username_present","error_present","restore","sync","load_catalog","catalog_loaded","sync_success","candidate_retained","set_hint","collector_hint","scan_candidate_included","stable","ocr_available","ocr_name_available","set_guess_available","collector_guess_available"}
_DEBUG_FLOAT_FIELDS={"score"}
_DEBUG_SERVER_RE=re.compile(r"^[A-Za-z0-9.:-]{1,253}(?::[0-9]{1,5})?$")
_DEBUG_EXCEPTION_RE=re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


def set_debug_mode(enabled: bool, callback=None) -> None:
    """Enable allowlisted diagnostic events and optionally forward them to the UI."""
    global DEBUG_MODE, _DEBUG_CALLBACK
    DEBUG_MODE = bool(enabled)
    _DEBUG_CALLBACK = callback


def get_debug_history() -> list[str]:
    """Return a copy of recent structured diagnostics for UI initialization."""
    return list(_DEBUG_HISTORY)


def _safe_debug_url(value: str) -> str:
    """Return URL origin/path only; never include query strings or credentials."""
    try:
        parsed=urlsplit(str(value or ""))
        host=parsed.hostname or ""
        if parsed.port:
            host=f"{host}:{parsed.port}"
        return f"{parsed.scheme}://{host}{parsed.path}"
    except Exception:
        return "<unavailable>"


def _safe_debug_server(value: str) -> str:
    """Return only a validated host/port; discard userinfo, paths and query data."""
    try:
        parsed=urlsplit(str(value or ""))
        host=parsed.hostname or ""
        if not re.fullmatch(r"[A-Za-z0-9.:-]{1,253}",host):
            return "unavailable"
        if parsed.port:
            host=f"{host}:{parsed.port}"
        return host
    except (TypeError,ValueError):
        return "unavailable"


def _safe_debug_endpoint(value: str) -> str:
    """Map paths to fixed route labels; never log dynamic path segments."""
    route=str(value or "").split("?",1)[0]
    allowed={"/login","/login/mfa","/logout","/scanner/mobile/","/api/scanner/mobile/options"}
    return route if route in allowed else "/<other>"


def _safe_debug_field(name: str, value):
    """Accept only explicitly typed diagnostic metadata; arbitrary strings never pass."""
    if name in _DEBUG_ENUM_VALUES:
        return value if type(value) is str and value in _DEBUG_ENUM_VALUES[name] else None
    if name=="server":
        return value if type(value) is str and (value=="local-only" or _DEBUG_SERVER_RE.fullmatch(value)) else None
    if name=="exception":
        return value if type(value) is str and _DEBUG_EXCEPTION_RE.fullmatch(value) else None
    if name in _DEBUG_INTEGER_FIELDS:
        return value if type(value) is int and 0<=value<=1_000_000_000 else None
    if name in _DEBUG_BOOLEAN_FIELDS:
        return value if type(value) is bool else None
    if name in _DEBUG_FLOAT_FIELDS:
        return round(float(value),1) if type(value) in {int,float} and 0<=float(value)<=100 else None
    return None


# Single source of truth: raised by login_to_server and allowlisted below, so the
# two cannot drift apart (that drift hid this message behind "details omitted").
_TURNSTILE_UNSUPPORTED_MESSAGE = (
    "This server requires a browser check (Cloudflare Turnstile) at sign-in, "
    "which the desktop scanner cannot complete. Ask the server administrator "
    "to turn it off for scanner use, or use the mobile scanner page."
)

_SAFE_EXCEPTION_MESSAGES = frozenset({
    # Exact, application-defined messages that are deliberately safe to show in
    # the scanner UI. Arbitrary remote text and dynamic exception details are not.
    "Invalid username or password.",
    "That code was not valid.",
    "This account must set up two-step login first. Sign in on the CardScanner website once to finish setup, then try again here.",
    "Deck conflict",
    "Deck-assigned card cannot be vending",
    "SHA256 verification failed.",
    _TURNSTILE_UNSUPPORTED_MESSAGE,
    # Fixed, reviewed text raised by this module for the user. Server-supplied or
    # interpolated text is deliberately absent. A unit test fails if a new fixed
    # raise message is added without being listed here.
    "Enter a full http:// or https:// CardScanner server URL without credentials or query parameters.",
    "CardScanner server URL is not configured",
    "Sign in to CardScanner before using server features",
    "CardScanner session has no CSRF token; sign in again",
    "The server login page did not provide its CSRF token. Check that this URL points directly to CardScanner, not a proxy landing page.",
    "The sign-in expired. Please sign in again.",
    "That code was not accepted.",
    "The server did not keep the login session when opening the scanner page.",
    "The server opened the scanner page but did not provide its session CSRF token.",
    "CardScanner rejected the login session (HTTP 401). The username/password may be incorrect, the account may be inactive, or a proxy may be dropping the session cookie.",
    "The account is not authorized to use the card scanner.",
    "Saved session has expired; please sign in again.",
    "Saved account is not authorized to scan.",
    "SQLite integrity_check failed for the downloaded art catalog.",
    "Downloaded TCGCSV snapshot is missing success=true.",
    "Downloaded TCGCSV snapshot is missing its results array.",
    "Downloaded TCGCSV snapshot has no sourceUpdated marker.",
    "Download response checksum header did not match the manifest.",
    "Download exceeded the size advertised by the server.",
    "Sign in to CardScanner before saving server scans",
    "Server rejected scan",
    "Scryfall fuzzy lookup returned no card name.",
    # Fixed fallbacks that are assigned to a variable before being raised.
    "The server returned to its login page; the credentials were not accepted.",
    "This account is not permitted to use the scanner.",
})


def _safe_response_error(response) -> str | None:
    """Return only an exact, reviewed CardScanner API error string."""
    if response is None:
        return None
    try:
        body = response.json()
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    message = body.get("error") or body.get("message")
    if type(message) is str and message in _SAFE_EXCEPTION_MESSAGES:
        return message
    return None


def _safe_exception_message(exc: Exception) -> str:
    """Keep exact known-safe app messages; never copy arbitrary exception text."""
    name=type(exc).__name__
    if not _DEBUG_EXCEPTION_RE.fullmatch(name):
        name="Exception"
    message = exc.args[0] if len(exc.args) == 1 and type(exc.args[0]) is str else None
    if message in _SAFE_EXCEPTION_MESSAGES:
        return message
    return f"{name} (details omitted for security)"


def _safe_exception_traceback(exc: Exception) -> str:
    """Return source locations only; exception text may contain credentials."""
    frames=traceback.extract_tb(exc.__traceback__)[-8:] if exc.__traceback__ else []
    locations=[f"{os.path.basename(frame.filename)}:{int(frame.lineno)} in {frame.name}" for frame in frames]
    summary=_safe_exception_message(exc)
    return summary+("\n"+"\n".join(locations) if locations else "")


def debug_event(event: str, **fields) -> None:
    """Write only named diagnostic events and typed allowlisted fields to every sink."""
    if not DEBUG_MODE:
        return
    label=_DEBUG_EVENT_LABELS.get(event)
    allowed=_DEBUG_EVENT_FIELDS.get(event)
    if label is None or allowed is None:
        return
    safe_fields=[]
    for name in sorted(allowed):
        if name not in fields:
            continue
        safe_value=_safe_debug_field(name,fields[name])
        if safe_value is None:
            continue
        if type(safe_value) is bool:
            rendered="true" if safe_value else "false"
        elif type(safe_value) is float:
            rendered=f"{safe_value:.1f}"
        else:
            rendered=str(safe_value)
        safe_fields.append(f"{name}={rendered}")
    safe_message=label+(": "+"; ".join(safe_fields) if safe_fields else "")
    _DEBUG_HISTORY.append(safe_message)
    if len(_DEBUG_HISTORY)>500:
        del _DEBUG_HISTORY[:-500]
    print(f"[DEBUG] {safe_message}",flush=True)
    callback=_DEBUG_CALLBACK
    if callback is not None:
        try:
            callback(safe_message)
        except Exception:
            pass


def _debug_response(stage: str, response) -> None:
    """Log transport status only; never inspect URLs, headers, cookies or bodies."""
    if not DEBUG_MODE:
        return
    history=getattr(response,"history",[]) or []
    status=getattr(response,"status_code",0)
    if type(status) is not int:
        status=0
    debug_event("http.response",stage=stage,status=status,redirects=len(history))

def _access_headers():
    headers = {"User-Agent": f"MTGScanner/{SCANNER_DEVICE}"}
    if CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET:
        headers["CF-Access-Client-Id"] = CF_ACCESS_CLIENT_ID
        headers["CF-Access-Client-Secret"] = CF_ACCESS_CLIENT_SECRET
    return headers


def _persist_server_session():
    data = {
        "server_url": SERVER_URL,
        "username": SESSION_USERNAME,
        "csrf_token": SESSION_CSRF_TOKEN,
        "cookies": [
            {"name": cookie.name, "value": cookie.value, "domain": cookie.domain,
             "path": cookie.path, "secure": bool(cookie.secure), "expires": cookie.expires}
            for cookie in SERVER_SESSION.cookies if cookie.name and cookie.value
        ],
    }
    parent = os.path.dirname(SESSION_FILE) or "."
    os.makedirs(parent, mode=0o700, exist_ok=True)
    temp_path = f"{SESSION_FILE}.tmp"
    fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, SESSION_FILE)
        try:
            os.chmod(SESSION_FILE, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise


def _load_saved_server_session():
    global SESSION_USERNAME, SESSION_CSRF_TOKEN, SESSION_AUTHENTICATED
    try:
        with open(SESSION_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("cookies"), list)
            or str(data.get("server_url") or "") != SERVER_URL
        ):
            SERVER_SESSION.cookies.clear()
            return False
        SERVER_SESSION.cookies.clear()
        for item in data["cookies"]:
            if not isinstance(item, dict) or not item.get("name") or not item.get("value"):
                continue
            SERVER_SESSION.cookies.set(
                str(item["name"]), str(item["value"]),
                domain=str(item.get("domain") or ""), path=str(item.get("path") or "/"),
                secure=bool(item.get("secure")), expires=item.get("expires"),
            )
        SESSION_USERNAME = str(data.get("username") or "").strip()
        SESSION_CSRF_TOKEN = str(data.get("csrf_token") or "").strip()
        SESSION_AUTHENTICATED = bool(SESSION_USERNAME and SESSION_CSRF_TOKEN and len(SERVER_SESSION.cookies))
        return SESSION_AUTHENTICATED
    except (OSError, ValueError, TypeError):
        return False


def logout_from_server():
    """Invalidate the server-side Flask session before removing its local cookie."""
    if SESSION_AUTHENTICATED and SERVER_URL:
        try:
            response = server_request("POST", "/logout", timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
        except Exception as exc:
            print(f"[AUTH] Server logout could not be confirmed: {_safe_exception_message(exc)}")
    clear_server_session()


def clear_server_session():
    global SESSION_USERNAME, SESSION_CSRF_TOKEN, SESSION_AUTHENTICATED
    SERVER_SESSION.cookies.clear()
    SESSION_USERNAME = ""
    SESSION_CSRF_TOKEN = ""
    SESSION_AUTHENTICATED = False
    for path in (SESSION_FILE, f"{SESSION_FILE}.tmp"):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(f"[AUTH] Could not remove saved session file {path}: {_safe_exception_message(exc)}")


def server_authenticated() -> bool:
    return bool(SERVER_URL and SESSION_AUTHENTICATED)


def server_request(method: str, path: str, **kwargs):
    """Send a request using the signed-in CardScanner account session."""
    if not SERVER_URL:
        raise RuntimeError("CardScanner server URL is not configured")
    if not SESSION_AUTHENTICATED:
        raise RuntimeError("Sign in to CardScanner before using server features")

    headers = dict(kwargs.pop("headers", {}) or {})
    timeout = kwargs.pop("timeout", REQUEST_TIMEOUT)
    headers.update(_access_headers())
    if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
        if not SESSION_CSRF_TOKEN:
            raise RuntimeError("CardScanner session has no CSRF token; sign in again")
        headers["X-CSRFToken"] = SESSION_CSRF_TOKEN
    debug_event("api.request_started",method=method.upper(),endpoint=_safe_debug_endpoint(path))
    try:
        response = SERVER_SESSION.request(
            method.upper(), f"{SERVER_URL}{path}", headers=headers,
            timeout=timeout, **kwargs
        )
        _debug_response("API request",response)
    except Exception as exc:
        debug_event("api.request_failed",method=method.upper(),endpoint=_safe_debug_endpoint(path),exception=type(exc).__name__)
        raise
    if response.status_code == 401:
        clear_server_session()
    return response


def _login_page_error(response) -> str:
    """Extract a human-readable Flask login message without exposing form values."""
    messages = re.findall(
        r'<div class=["\']status error-text["\'][^>]*>(.*?)</div>',
        str(getattr(response, "text", "") or ""),
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = []
    for message in messages:
        message = re.sub(r"<[^>]+>", " ", message)
        message = re.sub(r"\s+", " ", html.unescape(message)).strip()
        if message:
            cleaned.append(message)
    return "; ".join(cleaned)


_CSRF_PATTERN = r'<meta\s+name=["\']csrf-token["\']\s+content=["\']([^"\']+)["\']'
_MFA_PENDING_USERNAME = ""


def login_to_server(username: str, password: str, mfa_code: str = "") -> dict:
    """Authenticate with the normal CardScanner login; never persist the password.

    If the account uses two-step login the result has ``mfa_required`` set (and
    the half-finished sign-in is kept); pass the code to ``submit_mfa_code``, or
    give ``mfa_code`` here when it is already known.
    """
    global SESSION_USERNAME, SESSION_CSRF_TOKEN, SESSION_AUTHENTICATED, _MFA_PENDING_USERNAME
    _MFA_PENDING_USERNAME = ""
    if not SERVER_URL:
        return {"success": False, "error": "Choose a CardScanner server before signing in."}
    username = str(username or "").strip()
    if not username or not password:
        return {"success": False, "error": "Enter both your CardScanner username and password."}

    SERVER_SESSION.cookies.clear()
    SESSION_USERNAME = ""
    SESSION_CSRF_TOKEN = ""
    SESSION_AUTHENTICATED = False
    headers = _access_headers()
    debug_event("login.started",server=_safe_debug_server(SERVER_URL))
    csrf_pattern = r'<meta\s+name=["\']csrf-token["\']\s+content=["\']([^"\']+)["\']'
    try:
        login_page = SERVER_SESSION.get(
            f"{SERVER_URL}/login", headers=headers, timeout=REQUEST_TIMEOUT
        )
        login_page.raise_for_status()
        _debug_response("GET /login", login_page)
        if urlsplit(login_page.url).path.rstrip("/") != "/login":
            raise RuntimeError(
                f"Expected the CardScanner login page at {SERVER_URL}, "
                f"but the server redirected to {login_page.url}."
            )
        match = re.search(csrf_pattern, login_page.text, flags=re.IGNORECASE)
        debug_event("login.csrf_marker",present=bool(match))
        if not match:
            raise RuntimeError(
                "The server login page did not provide its CSRF token. "
                "Check that this URL points directly to CardScanner, not a proxy landing page."
            )

        # Send the user to the scanner page after login. Flask accepts this next
        # destination for normal member accounts as well as administrators.
        login = SERVER_SESSION.post(
            f"{SERVER_URL}/login",
            data={
                "username": username,
                "password": password,
                "csrf_token": match.group(1),
                "next": "/scanner/mobile/",
            },
            headers=headers,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
        )
        login.raise_for_status()
        _debug_response("POST /login", login)
        final_path = urlsplit(login.url).path.rstrip("/")
        if final_path == "/login/mfa":
            _MFA_PENDING_USERNAME = username
            if mfa_code:
                return submit_mfa_code(mfa_code)
            return {
                "success": False, "mfa_required": True,
                "error": "Enter the code from your authenticator app.",
            }
        if final_path == "/login/mfa/setup":
            raise RuntimeError(
                "This account must set up two-step login first. Sign in on the CardScanner "
                "website once to finish setup, then try again here."
            )
        if final_path == "/login":
            detail = _login_page_error(login)
            if "cf-turnstile" in login_page.text or "verification failed" in detail.lower():
                # The server asks for a browser check this app cannot complete.
                detail = _TURNSTILE_UNSUPPORTED_MESSAGE
            if not detail:
                detail = "The server returned to its login page; the credentials were not accepted."
            raise RuntimeError(detail)
        return _finish_server_login(username, headers)
    except Exception as exc:
        debug_event("login.failed",exception=type(exc).__name__)
        clear_server_session()
        return {"success": False, "error": _safe_exception_message(exc)}


def submit_mfa_code(code: str) -> dict:
    """Finish a sign-in that is waiting for its two-step code (authenticator or recovery code)."""
    global _MFA_PENDING_USERNAME
    username, _MFA_PENDING_USERNAME = _MFA_PENDING_USERNAME, ""
    if not SERVER_URL or not username:
        return {"success": False, "error": "Sign in with your password first."}
    headers = _access_headers()
    try:
        page = SERVER_SESSION.get(f"{SERVER_URL}/login/mfa", headers=headers, timeout=REQUEST_TIMEOUT)
        page.raise_for_status()
        _debug_response("GET /login/mfa", page)
        match = re.search(_CSRF_PATTERN, page.text, flags=re.IGNORECASE)
        if urlsplit(page.url).path.rstrip("/") != "/login/mfa" or not match:
            raise RuntimeError("The sign-in expired. Please sign in again.")
        result = SERVER_SESSION.post(
            f"{SERVER_URL}/login/mfa",
            data={"code": str(code or "").strip(), "csrf_token": match.group(1)},
            headers=headers, timeout=REQUEST_TIMEOUT, allow_redirects=True,
        )
        result.raise_for_status()
        _debug_response("POST /login/mfa", result)
        if urlsplit(result.url).path.rstrip("/") in {"/login", "/login/mfa"}:
            raise RuntimeError(_login_page_error(result) or "That code was not accepted.")
        return _finish_server_login(username, headers)
    except Exception as exc:
        debug_event("mfa.failed",exception=type(exc).__name__)
        clear_server_session()
        return {"success": False, "error": _safe_exception_message(exc)}


def _finish_server_login(username: str, headers: dict) -> dict:
    """Confirm the signed-in session works for the scanner API, then save it."""
    global SESSION_USERNAME, SESSION_CSRF_TOKEN, SESSION_AUTHENTICATED
    csrf_pattern = _CSRF_PATTERN
    scanner_page = SERVER_SESSION.get(
        f"{SERVER_URL}/scanner/mobile/", headers=headers, timeout=REQUEST_TIMEOUT
    )
    scanner_page.raise_for_status()
    _debug_response("GET /scanner/mobile/", scanner_page)
    if urlsplit(scanner_page.url).path.rstrip("/") == "/login":
        detail = _login_page_error(scanner_page)
        raise RuntimeError(
            detail or "The server did not keep the login session when opening the scanner page."
        )
    csrf = re.search(csrf_pattern, scanner_page.text, flags=re.IGNORECASE)
    if not csrf:
        raise RuntimeError(
            "The server opened the scanner page but did not provide its session CSRF token."
        )

    # Verify the authenticated scanner API before marking or persisting the
    # desktop session. A login-page CSRF token alone is not proof of login.
    debug_event("login.options_check")
    response = SERVER_SESSION.get(
        f"{SERVER_URL}/api/scanner/mobile/options",
        headers=headers,
        timeout=REQUEST_TIMEOUT,
    )
    _debug_response("GET /api/scanner/mobile/options", response)
    if response.status_code == 401:
        raise RuntimeError(
            "CardScanner rejected the login session (HTTP 401). "
            "The username/password may be incorrect, the account may be inactive, "
            "or a proxy may be dropping the session cookie."
        )
    if response.status_code == 403:
        try:
            detail = response.json().get("error") or "This account is not permitted to use the scanner."
        except Exception:
            detail = "This account is not permitted to use the scanner."
        raise RuntimeError(detail)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or data.get("success") is not True:
        raise RuntimeError(
            (data.get("error") if isinstance(data, dict) else None)
            or "The account is not authorized to use the card scanner."
        )

    SESSION_USERNAME = username
    SESSION_CSRF_TOKEN = csrf.group(1)
    SESSION_AUTHENTICATED = True
    _persist_server_session()
    debug_event("login.saved")
    return {
        "success": True,
        "username": SESSION_USERNAME,
        "people": data.get("people") or [],
        "locations": data.get("locations", data.get("storage_locations", [])) or [],
    }


def restore_server_session() -> dict:
    """Validate a previously saved session before allowing access to server data."""
    global SESSION_AUTHENTICATED, SESSION_CSRF_TOKEN, SESSION_USERNAME
    debug_event("session.check",server=_safe_debug_server(SERVER_URL))
    if not _load_saved_server_session() or not SERVER_URL:
        debug_event("session.unavailable")
        return {"success": False, "error": "No saved CardScanner account session."}
    debug_event("session.validate")
    headers = _access_headers()
    csrf_pattern = r'<meta\s+name=["\']csrf-token["\']\s+content=["\']([^"\']+)["\']'
    try:
        page = SERVER_SESSION.get(f"{SERVER_URL}/scanner/mobile/", headers=headers, timeout=REQUEST_TIMEOUT)
        page.raise_for_status()
        _debug_response("GET /scanner/mobile/ (restore session)", page)
        csrf = re.search(csrf_pattern, page.text, flags=re.IGNORECASE)
        if not csrf:
            raise RuntimeError("Saved session has expired; please sign in again.")
        SESSION_CSRF_TOKEN = csrf.group(1)
        response = SERVER_SESSION.get(
            f"{SERVER_URL}/api/scanner/mobile/options", headers=headers, timeout=REQUEST_TIMEOUT
        )
        _debug_response("GET /api/scanner/mobile/options (restore session)", response)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or data.get("success") is not True:
            raise RuntimeError((data.get("error") if isinstance(data, dict) else None)
                               or "Saved account is not authorized to scan.")
        SESSION_AUTHENTICATED = True
        _persist_server_session()
        return {"success": True, "username": SESSION_USERNAME}
    except Exception as exc:
        debug_event("session.failed",exception=type(exc).__name__)
        clear_server_session()
        return {"success": False, "error": _safe_exception_message(exc)}


def configure_server_url(value: str, *, restore_session: bool = True) -> dict:
    """Switch the active server without reusing another server's login cookie."""
    global SERVER_URL, SESSION_FILE, SESSION_USERNAME, SESSION_CSRF_TOKEN, SESSION_AUTHENTICATED
    normalized = _normalize_server_url(value)
    changed = normalized != SERVER_URL
    debug_event("server.selected",server=_safe_debug_server(normalized) if normalized else "local-only")
    if changed:
        SERVER_URL = normalized
        SESSION_FILE = _session_file_for_server(SERVER_URL)
        SERVER_SESSION.cookies.clear()
        SESSION_USERNAME = ""
        SESSION_CSRF_TOKEN = ""
        SESSION_AUTHENTICATED = False

    restored = {"success": False, "error": "Local-only mode has no server session."}
    if restore_session and SERVER_URL:
        restored = restore_server_session()
    return {
        "success": True,
        "changed": changed,
        "server_url": SERVER_URL,
        "authenticated": bool(SESSION_AUTHENTICATED),
        "username": SESSION_USERNAME,
        "session_restore": restored,
    }


_load_saved_server_session()
OCR_AVAILABLE = easyocr is not None and not OCR_DISABLED
OCR_GPU_SETTING = os.environ.get("MTG_OCR_GPU", "auto").strip().lower()
if not OCR_AVAILABLE:
    OCR_GPU = False
elif OCR_GPU_SETTING in {"0", "false", "no", "off", "cpu"}:
    OCR_GPU = False
elif OCR_GPU_SETTING in {"1", "true", "yes", "on", "gpu"}:
    OCR_GPU = True
else:
    # Auto-detect CUDA or AMD ROCm. PyTorch exposes ROCm through the
    # torch.cuda API as well, so this works for ROCm-enabled builds.
    OCR_GPU = bool(torch is not None and torch.cuda.is_available())

if torch is not None:
    try:
        if getattr(torch.version, "hip", None):
            print(f"[OCR] PyTorch ROCm detected: {torch.version.hip}; GPU available={torch.cuda.is_available()}")
        else:
            print(f"[OCR] PyTorch CUDA available={torch.cuda.is_available()}")
    except Exception as exc:
        print(f"[OCR] Could not query PyTorch GPU status: {_safe_exception_message(exc)}")
elif OCR_AVAILABLE:
    print("[OCR] PyTorch is unavailable; EasyOCR will use CPU.")

if OCR_DISABLED:
    print("[OCR] CardScanner Lite build: PyTorch and EasyOCR are disabled.")
elif not OCR_AVAILABLE:
    print("[OCR] EasyOCR could not be imported; OCR-dependent recognition is disabled.")
SCRYFALL_USER_AGENT = os.environ.get("MTG_SCRYFALL_USER_AGENT", f"MTGScannerClient/2.0 ({SCANNER_DEVICE})")
SCRYFALL_CACHE_FILE = os.path.join(DATA_DIR, "scryfall_print_cache.json")
SCRYFALL_LOOKUP_ENABLED = os.environ.get("MTG_SCRYFALL_LOOKUP_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
SCRYFALL_TIMEOUT = float(os.environ.get("MTG_SCRYFALL_TIMEOUT", "8"))

cards_by_name = {}
cards_by_set = {}
cards_by_set_collector = {}
all_card_sets = set()
all_multiface_names = set()
multiface_name_by_alias = {}
all_card_names = []
all_hashes_flat = []
tcg_prices = {}
LAST_OCR_NAME_GUESS = ""
LAST_OCR_NAME_SCORE = 0.0

def _prepare_easyocr_model_directory():
    """Use a writable user cache and seed it from packaged EasyOCR model files."""
    configured = os.environ.get("MTG_EASYOCR_MODEL_DIR", "").strip()
    model_dir = os.path.abspath(os.path.expanduser(
        configured or os.path.join(DATA_DIR, "easyocr-models")
    ))
    os.makedirs(model_dir, exist_ok=True)

    bundle_root = getattr(sys, "_MEIPASS", SCRIPT_DIR)
    bundled_models = os.path.join(bundle_root, "easyocr_models")
    if not os.path.isdir(bundled_models):
        bundled_models = os.path.join(SCRIPT_DIR, "easyocr_models")
    if os.path.isdir(bundled_models):
        for source in os.scandir(bundled_models):
            if not source.is_file():
                continue
            destination = os.path.join(model_dir, source.name)
            if not os.path.isfile(destination):
                try:
                    shutil.copy2(source.path, destination)
                except OSError as exc:
                    print(f"[OCR] Could not copy bundled model {source.name}: {_safe_exception_message(exc)}")
    return model_dir


EASYOCR_MODEL_DIR = _prepare_easyocr_model_directory()
reader = None
if OCR_AVAILABLE:
    print(f"Initializing EasyOCR reader (GPU={OCR_GPU})...")
    try:
        reader = easyocr.Reader(
            ["en"],
            gpu=OCR_GPU,
            model_storage_directory=EASYOCR_MODEL_DIR,
        )
    except Exception as exc:
        print(f"[!] EasyOCR GPU initialization failed ({_safe_exception_message(exc)}); falling back to CPU.")
        OCR_GPU = False
        reader = easyocr.Reader(
            ["en"],
            gpu=False,
            model_storage_directory=EASYOCR_MODEL_DIR,
        )
    OCR_AVAILABLE = reader is not None


def _normalize_camera_source(source=None):
    """Normalize numeric camera indexes while preserving explicit V4L2 paths."""
    raw = VIDEO_SOURCE if source is None else source
    value = str(raw).strip()
    return int(value) if value.isdigit() else value


CAMERA_BACKEND_OVERRIDES = {}


def camera_backend_candidates():
    """Return OpenCV capture backends in a platform-appropriate preference order."""
    system = platform.system().casefold()
    if system == "windows":
        names = ("CAP_DSHOW", "CAP_MSMF", "CAP_ANY")
    elif system == "darwin":
        names = ("CAP_AVFOUNDATION", "CAP_ANY")
    else:
        names = ("CAP_V4L2", "CAP_ANY")

    backends = []
    for name in names:
        backend = getattr(cv2, name, None)
        if backend is not None and backend not in backends:
            backends.append(backend)
    return backends or [getattr(cv2, "CAP_ANY", 0)]


def probe_camera_source(source):
    """Find and remember a backend that can actually deliver a frame from a camera."""
    normalized = _normalize_camera_source(source)
    source_key = str(normalized)
    for backend in camera_backend_candidates():
        capture = cv2.VideoCapture(normalized, backend)
        try:
            if not capture.isOpened():
                continue
            ok, frame = capture.read()
            if not ok or frame is None or not getattr(frame, "size", 0):
                continue
            CAMERA_BACKEND_OVERRIDES[source_key] = backend
            try:
                backend_name = capture.getBackendName()
            except Exception:
                backend_name = str(backend)
            return backend_name
        finally:
            capture.release()
    return None


def open_camera(source=None):
    """Open a camera using DirectShow/Media Foundation or V4L2 as appropriate."""
    normalized = _normalize_camera_source(source)
    source_key = str(normalized)
    preferred = CAMERA_BACKEND_OVERRIDES.get(source_key)
    backends = camera_backend_candidates()
    if preferred in backends:
        backends = [preferred] + [backend for backend in backends if backend != preferred]

    last_capture = None
    for backend in backends:
        capture = cv2.VideoCapture(normalized, backend)
        last_capture = capture
        if capture.isOpened():
            return capture
        capture.release()
    # Return a closed capture object so the GUI can display its normal camera error.
    return last_capture if last_capture is not None else cv2.VideoCapture(normalized)


def describe_camera_source(source=None):
    return str(_normalize_camera_source(source))


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_downloaded_art_database(path: str, manifest_entry: dict) -> dict:
    """Reject an invalid or unexpectedly incomplete art-hash database."""
    conn = sqlite3.connect(path, timeout=30)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if not integrity or str(integrity[0]).lower() != "ok":
            raise RuntimeError("SQLite integrity_check failed for the downloaded art catalog.")
        columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(card_art)").fetchall()
        }
        required = {
            "scryfall_id", "name", "set_code", "rarity",
            "tcgplayer_id", "phash", "collector_number",
        }
        if not required.issubset(columns):
            missing = ", ".join(sorted(required - columns))
            raise RuntimeError(f"Downloaded art catalog is missing required columns: {missing}")
        row_count = int(conn.execute("SELECT COUNT(*) FROM card_art").fetchone()[0])
        phash_count = int(conn.execute(
            "SELECT COUNT(*) FROM card_art WHERE COALESCE(TRIM(phash),'') <> ''"
        ).fetchone()[0])
        expected_rows = manifest_entry.get("row_count")
        expected_hashes = manifest_entry.get("phash_count")
        if expected_rows is not None and row_count != int(expected_rows):
            raise RuntimeError(
                f"Art catalog row count mismatch: downloaded {row_count}, server reported {expected_rows}."
            )
        if expected_hashes is not None and phash_count != int(expected_hashes):
            raise RuntimeError(
                f"Art hash count mismatch: downloaded {phash_count}, server reported {expected_hashes}."
            )
        return {"row_count": row_count, "phash_count": phash_count}
    finally:
        conn.close()


def _validate_downloaded_prices(path: str, _manifest_entry: dict | None = None) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Downloaded TCGCSV snapshot is not valid JSON: {_safe_exception_message(exc)}") from exc
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise RuntimeError("Downloaded TCGCSV snapshot is missing success=true.")
    rows = payload.get("results")
    if not isinstance(rows, list):
        raise RuntimeError("Downloaded TCGCSV snapshot is missing its results array.")
    if not payload.get("sourceUpdated"):
        raise RuntimeError("Downloaded TCGCSV snapshot has no sourceUpdated marker.")
    return {"price_rows": len(rows), "source_updated": str(payload["sourceUpdated"])}


def sync_server_data() -> dict:
    """Download changed the selected server's art hashes and TCGCSV prices safely.

    Files are written to temporary siblings, SHA256-checked, validated, and
    atomically replaced. A failed download never overwrites a working local copy.
    """
    if not SERVER_URL or not server_authenticated():
        return {
            "success": False,
            "error": "Sign in to CardScanner before synchronizing server data.",
            "downloaded": [],
            "skipped": [],
        }

    with _DATA_SYNC_LOCK:
        try:
            response = server_request("GET", "/api/scanner/client-data/manifest", timeout=DATA_SYNC_TIMEOUT)
            response.raise_for_status()
            manifest = response.json()
        except (requests.RequestException, ValueError) as exc:
            return {
                "success": False,
                "error": f"Could not retrieve the server data manifest: {_safe_exception_message(exc)}",
                "downloaded": [],
                "skipped": [],
            }

        if not isinstance(manifest, dict) or manifest.get("success") is not True:
            return {
                "success": False,
                "error": "The server returned an invalid scanner data manifest.",
                "downloaded": [],
                "skipped": [],
            }

        remote_files = manifest.get("files")
        if not isinstance(remote_files, dict):
            return {
                "success": False,
                "error": "The server manifest did not include a files object.",
                "downloaded": [],
                "skipped": [],
            }

        files = {
            "mtg_art_hashes.db": (
                DB_NAME,
                _validate_downloaded_art_database,
            ),
            "tcg_prices.json": (
                PRICE_FILE,
                _validate_downloaded_prices,
            ),
        }
        downloaded = []
        skipped = []
        errors = []
        details = {}

        for file_name, (local_path, validator) in files.items():
            entry = remote_files.get(file_name)
            if not isinstance(entry, dict) or not entry.get("available"):
                reason = entry.get("reason", "The server did not offer this data file.") if isinstance(entry, dict) else "Missing from server manifest."
                skipped.append(file_name)
                errors.append(f"{file_name}: {reason}")
                continue

            expected_sha = str(entry.get("sha256") or "").strip().lower()
            try:
                expected_size = int(entry.get("size"))
            except (TypeError, ValueError):
                expected_size = -1
            if len(expected_sha) != 64 or expected_size < 1:
                errors.append(f"{file_name}: server manifest has invalid size or SHA256.")
                continue

            if os.path.isfile(local_path):
                try:
                    if os.path.getsize(local_path) == expected_size and _sha256_file(local_path) == expected_sha:
                        skipped.append(file_name)
                        details[file_name] = {"status": "current", "size": expected_size}
                        continue
                except OSError:
                    pass

            download_path = f"/api/scanner/client-data/{file_name}"
            temp_path = f"{local_path}.download"
            digest = hashlib.sha256()
            received = 0
            try:
                parent = os.path.dirname(local_path) or "."
                os.makedirs(parent, exist_ok=True)
                try:
                    os.remove(temp_path)
                except FileNotFoundError:
                    pass

                with server_request(
                    "GET", download_path, timeout=DATA_SYNC_TIMEOUT, stream=True
                ) as download:
                    download.raise_for_status()
                    header_sha = str(download.headers.get("X-Scanner-File-SHA256") or "").lower()
                    if header_sha and header_sha != expected_sha:
                        raise RuntimeError("Download response checksum header did not match the manifest.")
                    with open(temp_path, "wb") as handle:
                        for chunk in download.iter_content(chunk_size=1024 * 1024):
                            if not chunk:
                                continue
                            received += len(chunk)
                            if received > expected_size:
                                raise RuntimeError("Download exceeded the size advertised by the server.")
                            digest.update(chunk)
                            handle.write(chunk)
                        handle.flush()
                        os.fsync(handle.fileno())

                if received != expected_size:
                    raise RuntimeError(
                        f"Incomplete download: received {received} bytes, expected {expected_size}."
                    )
                if digest.hexdigest() != expected_sha:
                    raise RuntimeError("SHA256 verification failed.")
                validated = validator(temp_path, entry)
                os.replace(temp_path, local_path)
                downloaded.append(file_name)
                details[file_name] = {
                    "status": "updated",
                    "size": received,
                    **validated,
                }
            except Exception as exc:
                errors.append(f"{file_name}: {_safe_exception_message(exc)}")
                try:
                    os.remove(temp_path)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass

        return {
            "success": not errors,
            "downloaded": downloaded,
            "skipped": skipped,
            "errors": errors,
            "details": details,
            "server_time": manifest.get("server_time"),
            "price_source_updated": manifest.get("price_source_updated"),
        }


def normalized_finish(is_foil_mode: bool) -> str:
    """Compatibility helper for the legacy Normal/Foil image matcher."""
    return "foil" if is_foil_mode else "normal"


def normalize_print_finish(value) -> str:
    """Preserve Scryfall's distinct nonfoil, foil, and etched finishes."""
    if isinstance(value, bool):
        return "foil" if value else "normal"
    raw = str(value or "normal").strip().casefold().replace("_", " ").replace("-", " ")
    raw = " ".join(raw.split())
    if raw in {"etched", "etched foil", "foil etched"}:
        return "etched"
    if raw in {
        "foil", "traditional foil", "surge foil", "galaxy foil",
        "textured foil", "glossy foil",
    }:
        return "foil"
    return "normal"


def supports_print_finish(finish, finishes=None) -> bool:
    """Return whether the printing explicitly advertises the requested finish."""
    wanted = normalize_print_finish(finish)
    available = {
        normalize_print_finish(value)
        for value in (finishes or [])
        if str(value or "").strip()
    }
    return wanted in available


def choose_supported_print_finish(preferred, finishes=None) -> str:
    """Choose a finish supported by the printing; unknown metadata never implies etched."""
    wanted = normalize_print_finish(preferred)
    available = {
        normalize_print_finish(value)
        for value in (finishes or [])
        if str(value or "").strip()
    }
    if not available:
        # The desktop art-hash catalog has no finish metadata. In that case,
        # preserve Normal/Foil preferences but never assume Etched is supported.
        return "normal" if wanted == "etched" else wanted
    if wanted in available:
        return wanted
    for candidate in ("normal", "foil", "etched"):
        if candidate in available:
            return candidate
    return wanted


def print_finish_label(value) -> str:
    return {
        "normal": "Normal",
        "foil": "Foil",
        "etched": "Etched Foil",
    }[normalize_print_finish(value)]


DOUBLE_SIDED_LAYOUTS = {
    "transform", "modal_dfc", "double_faced_token", "reversible_card",
}


def scryfall_printing_image_metadata(card: dict) -> dict:
    """Return face-specific image URLs for true double-sided Scryfall layouts."""
    if not isinstance(card, dict):
        card = {}
    layout = str(card.get("layout") or "").strip().casefold()
    raw_faces = card.get("card_faces")
    raw_faces = raw_faces if isinstance(raw_faces, list) else []
    face_names = [
        str(face.get("name") or "").strip()
        for face in raw_faces
        if isinstance(face, dict) and str(face.get("name") or "").strip()
    ]
    image_faces = []

    if layout in DOUBLE_SIDED_LAYOUTS:
        for index, face in enumerate(raw_faces):
            if not isinstance(face, dict):
                continue
            uris = face.get("image_uris")
            if not isinstance(uris, dict):
                continue
            image_url = uris.get("normal") or uris.get("large") or uris.get("png")
            if not image_url:
                continue
            side = "Front" if index == 0 else ("Back" if index == 1 else f"Face {index + 1}")
            image_faces.append({
                "side": side,
                "name": str(face.get("name") or "").strip(),
                "image_url": str(image_url),
            })

    # Single-faced cards, and layouts such as Adventure/Split that present
    # multiple names on one physical face, use the card-level image.
    if not image_faces:
        uris = card.get("image_uris")
        if isinstance(uris, dict):
            image_url = uris.get("normal") or uris.get("large") or uris.get("png")
            if image_url:
                image_faces = [{
                    "side": "Card",
                    "name": str(card.get("name") or "").strip(),
                    "image_url": str(image_url),
                }]
        if not image_faces and raw_faces:
            # Some API responses omit the top-level image for non-DFC layouts.
            first = raw_faces[0] if isinstance(raw_faces[0], dict) else {}
            uris = first.get("image_uris") if isinstance(first, dict) else None
            if isinstance(uris, dict):
                image_url = uris.get("normal") or uris.get("large") or uris.get("png")
                if image_url:
                    image_faces = [{
                        "side": "Card",
                        "name": str(first.get("name") or "").strip(),
                        "image_url": str(image_url),
                    }]

    return {
        "layout": layout,
        "face_names": face_names,
        "image_faces": image_faces,
        "image_url": image_faces[0]["image_url"] if image_faces else None,
    }


# ----------------- CV Math Helpers -----------------
def order_points(pts):
    rect = np.zeros((4, 2), dtype="float32")
    s = pts.sum(axis=1)
    rect[0] = pts[np.argmin(s)]
    rect[2] = pts[np.argmax(s)]
    diff = np.diff(pts, axis=1)
    rect[1] = pts[np.argmin(diff)]
    rect[3] = pts[np.argmax(diff)]
    return rect


def _normalize_collector_number(value: str) -> str:
    """Normalize collector-number text for comparison.

    Examples:
      219       -> 219
      0219      -> 219
      219/281   -> 219
      AFR-219   -> 219
      A-219     -> A-219  (kept distinct from the normal printed 219)
    """
    value = str(value or "").strip().lower()
    if not value:
        return ""
    value = value.replace(" ", "")
    if "/" in value:
        value = value.split("/", 1)[0]
    # Scryfall list exports can store SET-123; strip a three-letter set prefix.
    m = re.fullmatch(r"[a-z]{3}-(\d{1,4}[a-z]?)", value)
    if m:
        value = m.group(1)
    if re.fullmatch(r"\d+[a-z]?", value):
        if value[0].isdigit():
            prefix = re.match(r"0+", value)
            if prefix:
                value = value[len(prefix.group(0)):] or "0"
    return value


def parse_collector_number(words, raw_text=""):
    """Extract a plausible printed collector number from footer OCR.

    Modern collector numbers often appear as 207/281. Power/toughness also
    appears as a fraction (for example 1/1 or 10/10), so small fractions must
    not be mistaken for collector numbers. A single-digit standalone value
    is also too ambiguous to trust as OCR metadata.
    """
    text = str(raw_text or "")
    compact = re.sub(r"[^0-9a-z/ -]", " ", text.lower())

    # A collector-number fraction normally has a meaningful set-size
    # denominator. Small fractions are much more likely to be power/toughness.
    for match in re.finditer(r"\b(\d{1,4})\s*/\s*(\d{1,4})\b", compact):
        numerator, denominator = match.groups()
        if int(denominator) >= 50:
            return _normalize_collector_number(numerator)

    # OCR may separate the slash into three tokens: 207 / 281. Exclude the
    # components of every fraction from the standalone-number fallback so
    # values such as 1 / 1 and 10 / 10 cannot leak back in as candidates.
    toks = [re.sub(r"[^0-9a-z/]", "", str(word).lower()) for word in words]
    toks = [token for token in toks if token]
    fraction_components = set()
    for index in range(len(toks) - 2):
        if (
            re.fullmatch(r"\d{1,4}", toks[index])
            and toks[index + 1] == "/"
            and re.fullmatch(r"\d{1,4}", toks[index + 2])
        ):
            fraction_components.update((index, index + 1, index + 2))
            denominator = int(toks[index + 2])
            if denominator >= 50:
                return _normalize_collector_number(toks[index])

    # Do not guess single-digit numbers: they are too easily confused with
    # power/toughness, mana values, or other footer text. The operator can
    # still select the printing manually when the printed number is #1.
    candidates = [
        token
        for index, token in enumerate(toks)
        if index not in fraction_components
        and re.fullmatch(r"\d{2,4}[a-z]?", token)
    ]
    if not candidates:
        return None
    candidates.sort(
        key=lambda value: (
            len(re.sub(r"[^0-9]", "", value)) >= 3,
            len(value),
        ),
        reverse=True,
    )
    return _normalize_collector_number(candidates[0])

def printing_name_query_matches(candidate_name: str, query: str) -> bool:
    """Keep an existing printing candidate visible for partial name searches.

    The review panel searches as the user types. Requiring an exact full-name
    match here discarded the scan's own candidate for queries such as
    "Black", "Black Panth", or "Vanguard", even though it was just recognized.
    Match each typed word against the beginning of a distinct card-name word.
    """
    candidate_tokens = re.findall(r"[a-z0-9]+", str(candidate_name or "").casefold())
    query_tokens = re.findall(r"[a-z0-9]+", str(query or "").casefold())
    if not candidate_tokens or not query_tokens or len(query_tokens) > len(candidate_tokens):
        return False

    unmatched = list(candidate_tokens)
    for query_token in query_tokens:
        match_index = next(
            (index for index, candidate_token in enumerate(unmatched)
             if candidate_token.startswith(query_token)),
            None,
        )
        if match_index is None:
            return False
        unmatched.pop(match_index)
    return True


def build_printing_search_queries(
    name: str,
    *,
    ocr_set_code: str = "",
    ocr_collector_number: str = "",
    candidate_set_code: str = "",
    candidate_collector_number: str = "",
) -> list[str]:
    """Build progressively broader printing searches.

    OCR metadata is useful evidence, but it is not authoritative. Search the
    exact OCR combination first, then the current recognition candidate, then
    progressively relax the set/number constraints so a truncated OCR value
    cannot hide an otherwise valid printing.
    """
    name = " ".join(str(name or "").split())
    if len(name) < 2:
        return []

    ocr_set = str(ocr_set_code or "").strip().upper()
    ocr_number = str(ocr_collector_number or "").strip()
    candidate_set = str(candidate_set_code or "").strip().upper()
    candidate_number = str(candidate_collector_number or "").strip()

    queries = []
    seen = set()

    def add(*parts):
        query = " ".join(str(part or "").strip() for part in parts if str(part or "").strip())
        key = query.casefold()
        if query and key not in seen:
            seen.add(key)
            queries.append(query)

    # Most specific evidence first.
    add(name, ocr_set, ocr_number)
    add(name, candidate_set, candidate_number)

    # Only add a set-only search when that set hint exists. An empty set would
    # collapse to a name-only query and run before the candidate-set fallback.
    if ocr_set:
        add(name, ocr_set)
    if candidate_set:
        add(name, candidate_set)

    # A collector number can still be useful when the set symbol was unreadable.
    add(name, ocr_number)

    # Final fallback: search all printings by name and rank with available evidence.
    add(name)
    return queries


def _collector_match_rank(stored: str, target: str) -> int:
    """Return a preference score for matching a printed collector number.

    Exact numeric collector numbers win. Prefixed forms such as A-219 are a
    lower-priority match because a camera OCR of a normal printed card usually
    means the plain printed number 219.
    """
    stored = str(stored or "").strip().lower()
    target = _normalize_collector_number(target)
    if not stored or not target:
        return -1
    compact = stored.replace(" ", "")
    if compact == target:
        return 100
    # SET-219 is equivalent when the OCR separately identified that SET.
    m = re.fullmatch(r"[a-z]{3}-(\d{1,4}[a-z]?)", compact)
    if m and _normalize_collector_number(m.group(1)) == target:
        return 90
    # A-219 / similar promotional prefixes are intentionally lower priority.
    m = re.fullmatch(r"[a-z]+-(\\d{1,4}[a-z]?)", compact)
    if m and _normalize_collector_number(m.group(1)) == target:
        return 60
    return -1


# ----------------- Local Inventory Fallback -----------------
def init_inventory_db():
    conn = sqlite3.connect(INV_DB_NAME)
    c = conn.cursor()
    c.execute(
        """CREATE TABLE IF NOT EXISTS inventory
           (id INTEGER PRIMARY KEY AUTOINCREMENT,
            scryfall_id TEXT,
            name TEXT,
            set_code TEXT,
            rarity TEXT,
            price TEXT,
            owner TEXT DEFAULT 'Me',
            quantity INTEGER DEFAULT 1,
            scan_time DATETIME DEFAULT CURRENT_TIMESTAMP,
            finish TEXT DEFAULT 'normal',
            collector_number TEXT,
            tcgplayer_id TEXT,
            person_id TEXT,
            account_id TEXT,
            location TEXT,
            is_vending INTEGER DEFAULT 0)"""
    )
    for ddl in (
        "ALTER TABLE inventory ADD COLUMN quantity INTEGER DEFAULT 1",
        "ALTER TABLE inventory ADD COLUMN owner TEXT DEFAULT 'Me'",
        "ALTER TABLE inventory ADD COLUMN finish TEXT DEFAULT 'normal'",
        "ALTER TABLE inventory ADD COLUMN collector_number TEXT",
        "ALTER TABLE inventory ADD COLUMN tcgplayer_id TEXT",
        "ALTER TABLE inventory ADD COLUMN person_id TEXT",
        "ALTER TABLE inventory ADD COLUMN account_id TEXT",
        "ALTER TABLE inventory ADD COLUMN location TEXT",
        "ALTER TABLE inventory ADD COLUMN is_vending INTEGER DEFAULT 0",
    ):
        try:
            c.execute(ddl)
        except sqlite3.OperationalError:
            pass
    c.execute("UPDATE inventory SET finish='normal' WHERE finish IS NULL OR TRIM(finish)=''")
    conn.commit()
    conn.close()


def save_to_local_inventory(
    match, price, owner, finish, quantity=1, *, person_id=None, account_id=None,
    location=None, is_vending=False,
):
    init_inventory_db()
    conn = sqlite3.connect(INV_DB_NAME)
    c = conn.cursor()
    c.execute(
        """SELECT id, quantity FROM inventory
           WHERE scryfall_id = ? AND owner = ?
             AND IFNULL(NULLIF(finish,''),'normal') = ?
             AND IFNULL(person_id,'') = ? AND IFNULL(account_id,'') = ?
             AND IFNULL(location,'') = ? AND IFNULL(is_vending,0) = ?
           ORDER BY id LIMIT 1""",
        (match["id"], owner, finish, str(person_id or ""), str(account_id or ""), str(location or ""), int(bool(is_vending))),
    )
    existing = c.fetchone()
    if existing:
        quantity = max(1, int(quantity))
        new_qty = existing[1] + quantity
        c.execute(
            "UPDATE inventory SET quantity=?, scan_time=CURRENT_TIMESTAMP, price=? WHERE id=?",
            (new_qty, str(price), existing[0]),
        )
        print(f"[UPDATED LOCAL] {match['name']} {finish} qty increased to {new_qty} for {owner}.")
    else:
        c.execute(
            """INSERT INTO inventory
               (scryfall_id, name, set_code, rarity, price, owner, quantity, finish,
                collector_number, tcgplayer_id, person_id, account_id, location, is_vending)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                match["id"], match["name"], match["set"], match["rarity"], str(price), owner, max(1, int(quantity)), finish,
                match.get("collector_number"), match.get("tcg_id"), person_id, account_id, location, int(bool(is_vending)),
            ),
        )
        new_qty = max(1, int(quantity))
        print(f"[SAVED LOCAL] {match['name']} [{match['set']}] {finish} qty {new_qty} for {owner}.")
    conn.commit()
    conn.close()
    return {"success": True, "quantity": new_qty, "mode": "local"}


# ----------------- Remote Scanner API -----------------
def queue_scan(payload, account_username=None):
    record = {
        "server_url": SERVER_URL or None,
        "account_username": str(account_username or SESSION_USERNAME or "").strip() or None,
        "payload": payload,
    }
    with open(QUEUE_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")


def get_remote_prices(tcg_id):
    """Return the matching price from the synchronized server snapshot."""
    if not tcg_id or not SESSION_AUTHENTICATED:
        return None
    prices = tcg_prices.get(str(tcg_id).strip())
    if isinstance(prices, dict) and (
        prices.get("normal") is not None or prices.get("foil") is not None
    ):
        return {"normal": prices.get("normal"), "foil": prices.get("foil")}
    return None


def _request_scryfall_card(sid):
    headers = {
        "User-Agent": os.environ.get(
            "MTG_SCRYFALL_USER_AGENT",
            f"MTGScannerClient/1.0 ({SCANNER_DEVICE})",
        ),
        "Accept": "application/json",
    }
    response = requests.get(
        f"https://api.scryfall.com/cards/{sid}",
        headers=headers,
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return response.json()


def get_remote_card_pricing(match):
    """Retrieve current prices and printing metadata with the signed-in account."""
    if not SERVER_URL or not server_authenticated() or not match or not match.get("id"):
        return None
    sid = str(match.get("id")).strip()
    if not sid:
        return None

    try:
        response = server_request(
            "GET", f"/api/scanner/mobile/price/{sid}", timeout=REQUEST_TIMEOUT
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not data.get("success"):
            print(f"[REMOTE CARD] Server returned an invalid response (HTTP {response.status_code}).")
            return None
        tcg_id = data.get("tcgplayer_id")
        if tcg_id:
            match["tcg_id"] = tcg_id
        # Prefer the server catalog's authoritative Scryfall finish list.
        # Retain existing metadata only when the server has no finish data.
        finishes = data.get("finishes") or match.get("server_finishes") or match.get("finishes") or []
        match["server_finishes"] = finishes
        return {
            "normal": data.get("normal"),
            "foil": data.get("foil"),
            "finishes": finishes,
            "tcgplayer_id": tcg_id,
            "source_updated": data.get("source_updated"),
        }
    except requests.RequestException as exc:
        print(f"[REMOTE CARD] Request failed for {sid}: {_safe_exception_message(exc)}")
    except Exception as exc:
        print(f"[REMOTE CARD] Unexpected error for {sid}: {_safe_exception_message(exc)}")
    return None


def _option_name(item, *keys):
    if isinstance(item, dict):
        for key in keys:
            value = item.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        return ""
    return str(item or "").strip()


def _normalize_person_options(raw_people, raw_accounts=None):
    """Normalize legacy string lists and account-mapped person records.

    Supported examples include ["Me", "Friend"],
    [{"id": 7, "name": "Andrew", "account_id": 2, "account_name": "andrew"}],
    and accounts containing nested people/members arrays.
    """
    result = []
    seen = set()

    def add(person, inherited_account=None):
        if isinstance(person, str):
            person = {"name": person}
        if not isinstance(person, dict):
            return
        name = _option_name(person, "name", "display_name", "person_name", "username", "label")
        if not name:
            return
        account = inherited_account or {}
        if isinstance(account, str):
            account = {"name": account}
        if not isinstance(account, dict):
            account = {}
        account_name = _option_name(person, "account_name", "account_username") or _option_name(account, "name", "username", "display_name")
        account_id = person.get("account_id", account.get("id", account.get("account_id")))
        person_id = person.get("person_id", person.get("id"))
        key = (str(person_id or ""), str(account_id or ""), name.casefold())
        if key in seen:
            return
        seen.add(key)
        result.append({
            "id": person_id,
            "name": name,
            "account_id": account_id,
            "account_name": account_name,
        })

    for item in raw_people or []:
        if isinstance(item, dict) and any(isinstance(item.get(k), list) for k in ("people", "members", "persons")):
            for nested in item.get("people", item.get("members", item.get("persons", []))) or []:
                add(nested, item)
        else:
            add(item)
    for account in raw_accounts or []:
        if not isinstance(account, dict):
            continue
        for nested in account.get("people", account.get("members", account.get("persons", []))) or []:
            add(nested, account)
    return result


def _normalize_location_options(raw_locations):
    result = []
    seen = set()
    for item in raw_locations or []:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            continue
        name = _option_name(item, "name", "location", "label", "storage_location", "value")
        if not name:
            continue
        key = (str(item.get("id") or ""), name.casefold())
        if key in seen:
            continue
        seen.add(key)
        result.append({"id": item.get("id"), "name": name})
    return result


def fetch_scanner_options():
    """Load only the signed-in account's authorized people and locations."""
    raw_people = []
    raw_locations = []
    scanner_vending_default = True
    options_endpoint_ok = False
    if SERVER_URL and server_authenticated():
        try:
            response = server_request(
                "GET", "/api/scanner/mobile/options", timeout=REQUEST_TIMEOUT
            )
            response.raise_for_status()
            data = response.json()
            if isinstance(data, dict) and data.get("success") is True:
                raw_people = data.get("people") or []
                raw_locations = data.get("locations", data.get("storage_locations", [])) or []
                scanner_vending_default = bool(data.get("scanner_vending_default", True))
                options_endpoint_ok = True
        except Exception as exc:
            print(f"[OPTIONS] Could not load account scanner options: {_safe_exception_message(exc)}")

    people = _normalize_person_options(raw_people)
    if not SERVER_URL and not people:
        names = [
            x.strip()
            for x in os.environ.get("MTG_SCANNER_OWNERS", "Me,Trade Binder,Friend").split(",")
            if x.strip()
        ]
        people = _normalize_person_options(names or ["Me"])

    locations = _normalize_location_options(raw_locations)
    if not locations and not SERVER_URL:
        names = [
            x.strip()
            for x in os.environ.get("MTG_SCANNER_LOCATIONS", "").split(",")
            if x.strip()
        ]
        locations = _normalize_location_options(names)

    authenticated = bool(SERVER_URL and server_authenticated())
    return {
        "people": people,
        "locations": locations,
        "scanner_vending_default": scanner_vending_default,
        "options_endpoint_ok": options_endpoint_ok,
        "supports_account_mapping": any(
            p.get("id") is not None or p.get("account_id") is not None for p in people
        ),
        "authenticated": authenticated,
        "account_name": SESSION_USERNAME if SESSION_AUTHENTICATED else "",
        "requires_sign_in": bool(SERVER_URL and not authenticated),
    }


class ScannerAPIRejected(RuntimeError):
    """A well-formed API response explicitly rejected the scan."""


def post_remote_scan(payload):
    if not SERVER_URL or not server_authenticated():
        raise RuntimeError("Sign in to CardScanner before saving server scans")
    response = server_request(
        "POST", "/api/scanner/mobile/scan", json=payload, timeout=REQUEST_TIMEOUT
    )
    response.raise_for_status()
    data = response.json()
    if not data.get("success"):
        raise ScannerAPIRejected(data.get("error") or data.get("message") or "Server rejected scan")
    debug_event("scan.saved",duplicate=bool(data.get("duplicate",False)))
    return data


def _record_rejected_queued_scan(payload, error, status_code=None):
    """Preserve a queued payload rejected by server validation without retrying forever."""
    record = {
        "rejected_at": datetime.now(timezone.utc).isoformat(),
        "error": str(error),
        "status_code": status_code,
        "payload": payload,
    }
    with open(REJECTED_QUEUE_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")


def flush_pending_queue():
    if not SERVER_URL or not server_authenticated() or not os.path.exists(QUEUE_FILE):
        return 0
    try:
        with open(QUEUE_FILE, "r", encoding="utf-8") as f:
            lines = [line.strip() for line in f if line.strip()]
    except OSError:
        return 0
    if not lines:
        return 0

    remaining = []
    sent = 0
    rejected = 0
    for idx, line in enumerate(lines):
        payload = {}
        queued_account = ""
        queued_server = ""
        try:
            record = json.loads(line)
            if isinstance(record, dict) and isinstance(record.get("payload"), dict):
                payload = record["payload"]
                queued_account = str(record.get("account_username") or "").strip()
                queued_server = str(record.get("server_url") or "").strip().rstrip("/")
            else:
                # Pre-account queue lines have no safe server or collection identity.
                queued_account = ""
                queued_server = ""

            if not queued_server:
                _record_rejected_queued_scan(
                    {"queued_record": record},
                    "This offline scan has no originating CardScanner server. Review it and re-save it from the intended server.",
                )
                rejected += 1
                continue
            if queued_server != SERVER_URL:
                remaining.append(line)
                continue

            if not queued_account:
                _record_rejected_queued_scan(
                    {"queued_record": record},
                    "This offline scan has no originating CardScanner account. Review it and re-save it while signed in.",
                )
                rejected += 1
                continue
            if queued_account.casefold() != SESSION_USERNAME.casefold():
                remaining.append(line)
                continue

            post_remote_scan(payload)
            sent += 1
        except ScannerAPIRejected as exc:
            try:
                _record_rejected_queued_scan(payload, _safe_exception_message(exc))
                rejected += 1
                print(f"[QUEUE] Server rejected a pending scan; preserved in {REJECTED_QUEUE_FILE}: {_safe_exception_message(exc)}")
                continue
            except OSError as queue_exc:
                print(f"[QUEUE] Cannot preserve rejected scan: {_safe_exception_message(queue_exc)}")
                remaining.extend(lines[idx:])
                break
        except requests.HTTPError as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 401 and queued_account:
                # server_request clears the expired session. Keep this and later
                # entries associated with the account for the next sign-in.
                remaining.extend(lines[idx:])
                print("[QUEUE] CardScanner session expired; queued scans are waiting for sign-in.")
                break
            if status is not None and 400 <= status < 500:
                detail = f"Server rejected the scan (HTTP {status})."
                try:
                    _record_rejected_queued_scan(payload, detail, status)
                    rejected += 1
                    print(f"[QUEUE] Server rejected pending scan (HTTP {status}); preserved for review.")
                    continue
                except OSError as queue_exc:
                    print(f"[QUEUE] Cannot preserve rejected scan: {_safe_exception_message(queue_exc)}")
                    remaining.extend(lines[idx:])
                    break
            print(f"[QUEUE] Could not upload pending scan yet: {_safe_exception_message(exc)}")
            remaining.extend(lines[idx:])
            break
        except Exception as exc:
            print(f"[QUEUE] Could not upload pending scan yet: {_safe_exception_message(exc)}")
            remaining.extend(lines[idx:])
            break
    try:
        if remaining:
            with open(QUEUE_FILE, "w", encoding="utf-8") as f:
                f.write("\n".join(remaining) + "\n")
        else:
            os.remove(QUEUE_FILE)
    except OSError:
        pass
    if sent:
        print(f"[QUEUE] Uploaded {sent} pending scan(s) to the server.")
    if rejected:
        print(f"[QUEUE] {rejected} unscoped or rejected scan(s) were preserved for review in {REJECTED_QUEUE_FILE}.")
    return sent


def save_scan(
    match, price, owner, finish, quantity=1, *, person_id=None, account_id=None,
    location=None, location_id=None, is_vending=False,
):
    """Save one reviewed scan to the server or local inventory.

    The extra identity/location/vending fields are backward-compatible JSON
    additions. The server must validate and persist them; clients never enforce
    deck/vending invariants on their own.
    """
    payload = {
        "scryfall_id": match["id"],
        "name": match["name"],
        "set_code": match["set"],
        "rarity": match["rarity"],
        "collector_number": match.get("collector_number"),
        "tcgplayer_id": match.get("tcg_id"),
        "price": str(price),
        "owner": owner,
        "person_id": person_id,
        "account_id": account_id,
        "quantity": max(1, int(quantity)),
        "finish": finish,
        "location": location,
        "location_id": location_id,
        "storage_location": location,
        "is_vending": bool(is_vending),
        "vending": bool(is_vending),
        # Stable across network retries because the same payload is queued verbatim.
        "scan_id": str(uuid.uuid4()),
        "device": SCANNER_DEVICE,
        "scan_time": datetime.now(timezone.utc).isoformat(),
    }

    queued_account = SESSION_USERNAME if SESSION_AUTHENTICATED else None
    if SERVER_URL and server_authenticated():
        try:
            result = post_remote_scan(payload)
            flush_pending_queue()
            result["mode"] = "server"
            return result
        except ScannerAPIRejected as exc:
            print(f"[REMOTE] Scan rejected by server: {_safe_exception_message(exc)}")
            return {"success": False, "mode": "rejected", "error": _safe_exception_message(exc)}
        except requests.HTTPError as exc:
            # Do NOT silently queue validation/auth failures (e.g. trying to put
            # a deck-assigned card in vending). Retrying those would hide errors.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 401 and queued_account:
                # The session expired while submitting. Preserve the reviewed scan
                # with the original account so it can only be retried after sign-in.
                try:
                    queue_scan(payload, account_username=queued_account)
                except OSError as queue_exc:
                    return {"success": False, "mode": "error", "error": _safe_exception_message(queue_exc)}
                return {
                    "success": True,
                    "mode": "queued",
                    "error": "CardScanner session expired; scan queued for this account. Sign in again to upload it.",
                    "quantity": max(1, int(quantity)),
                }
            if status is not None and 400 <= status < 500:
                detail = _safe_response_error(getattr(exc, "response", None))
                if not detail:
                    detail = f"Server rejected the scan (HTTP {status})."
                print(f"[REMOTE] Scan rejected with HTTP {status}.")
                return {"success": False, "mode": "rejected", "error": detail, "status_code": status}
            print(f"[REMOTE] Server returned an HTTP error; queueing scan: {_safe_exception_message(exc)}")
        except (requests.ConnectionError, requests.Timeout) as exc:
            print(f"[REMOTE] Server unavailable; queueing scan: {_safe_exception_message(exc)}")
        except Exception as exc:
            print(f"[REMOTE] Scan failed; queueing scan: {_safe_exception_message(exc)}")
        try:
            queue_scan(payload, account_username=queued_account)
        except OSError as queue_exc:
            print(f"[!] Could not queue scan locally: {_safe_exception_message(queue_exc)}")
            return {"success": False, "mode": "error", "error": _safe_exception_message(queue_exc)}
        return {"success": True, "mode": "queued", "error": "Server unavailable; scan saved to the local retry queue.", "quantity": max(1, int(quantity))}

    if SERVER_URL:
        return {
            "success": False,
            "mode": "rejected",
            "error": "Sign in to CardScanner before saving. No local or unauthorized server write was attempted.",
        }

    # Local inventory mode is available only when no server URL is configured.
    return save_to_local_inventory(
        match, price, owner, finish, quantity=quantity, person_id=person_id,
        account_id=account_id, location=location, is_vending=is_vending,
    )


# ----------------- Data Loading -----------------
def build_local_catalog_indexes(entries):
    """Build reusable name, set, and exact set/collector indexes for printings."""
    name_index = {}
    set_index = {}
    set_collector_index = {}
    set_codes = set()
    multiface_names = set()
    multiface_alias_index = {}
    indexed_entries = list(entries)

    for entry in indexed_entries:
        name = str(entry.get("name") or "")
        set_code = str(entry.get("set") or "").strip().casefold()
        collector_key = _normalize_collector_number(entry.get("collector_number"))
        if set_code:
            set_codes.add(set_code)
            set_index.setdefault(set_code, []).append(entry)
            if collector_key:
                set_collector_index.setdefault(
                    (set_code, collector_key), []
                ).append(entry)

        aliases = card_name_aliases(name)
        if "//" in name:
            multiface_names.add(name.casefold())
            for alias in aliases:
                normalized_alias = str(alias or "").casefold().strip()
                if normalized_alias:
                    multiface_alias_index[normalized_alias] = name

        for alias in aliases:
            normalized_alias = str(alias or "").casefold().strip()
            if normalized_alias:
                name_index.setdefault(normalized_alias, []).append(entry)

    return (
        name_index,
        set_index,
        set_collector_index,
        set_codes,
        multiface_names,
        multiface_alias_index,
        indexed_entries,
    )


def _phash_to_int(value):
    """Convert an ImageHash/hex pHash to its unsigned 64-bit integer form."""
    try:
        raw = str(value).strip()
        if not re.fullmatch(r"[0-9a-fA-F]{1,16}", raw):
            return None
        return int(raw, 16)
    except (TypeError, ValueError):
        return None


def printing_review_key(card):
    """Return a Qt-safe string key for a printing review item.

    Printing dictionaries contain unsigned 64-bit hash values. Passing the
    whole dictionary through QListWidgetItem.setData can overflow Qt's signed
    integer conversion, so the GUI stores only this key in UserRole.
    """
    if not isinstance(card, dict):
        return ""
    printing_id = str(card.get("id") or "").strip()
    if printing_id:
        return f"scryfall:{printing_id}"
    fallback = (
        str(card.get("name") or "").strip().casefold(),
        str(card.get("set") or "").strip().casefold(),
        str(card.get("collector_number") or "").strip().casefold(),
    )
    return "printing:" + "|".join(fallback)


def hamming_distance_matrix(scan_hash_values, catalog_hash_values):
    """Vectorized 64-bit Hamming distances; rows are scans, columns are printings."""
    if not scan_hash_values or not catalog_hash_values:
        return np.empty((len(scan_hash_values), len(catalog_hash_values)), dtype=np.uint8)
    scans = np.asarray(scan_hash_values, dtype=np.uint64)
    catalog = np.asarray(catalog_hash_values, dtype=np.uint64)
    xor = np.bitwise_xor(scans[:, None], catalog[None, :])
    byte_values = xor.view(np.uint8).reshape(len(scans), len(catalog), 8)
    return np.unpackbits(byte_values, axis=2).sum(axis=2).astype(np.uint8)


def load_local_data():
    global cards_by_name, cards_by_set, cards_by_set_collector
    global all_card_sets, all_multiface_names, multiface_name_by_alias
    global all_card_names, all_hashes_flat
    global tcg_prices

    cards_by_name.clear()
    cards_by_set.clear()
    cards_by_set_collector.clear()
    all_card_sets.clear()
    all_multiface_names.clear()
    multiface_name_by_alias.clear()
    all_card_names.clear()
    all_hashes_flat.clear()
    tcg_prices.clear()

    if not os.path.exists(DB_NAME):
        print(f"Error: Could not find database at {DB_NAME}. Run build_db.py first.")
        return False

    print(f"Loading hashes from {DB_NAME} into memory...")
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()

    try:
        c.execute("SELECT scryfall_id, name, set_code, rarity, tcgplayer_id, phash, collector_number FROM card_art")
        rows = c.fetchall()
        has_cn = True
    except sqlite3.OperationalError:
        print("[!] WARNING: 'collector_number' column missing in mtg_art_hashes.db. Run update_collector_numbers.py first!")
        c.execute("SELECT scryfall_id, name, set_code, rarity, tcgplayer_id, phash FROM card_art")
        rows = c.fetchall()
        has_cn = False
    finally:
        conn.close()

    entries = []
    for row in rows:
        if has_cn:
            scryfall_id, name, set_code, rarity, tcg_id, phash_str, col_num = row
        else:
            scryfall_id, name, set_code, rarity, tcg_id, phash_str = row
            col_num = None
        try:
            phash = imagehash.hex_to_hash(phash_str)
            hash_int = _phash_to_int(phash)
            if hash_int is None:
                continue
        except Exception:
            continue
        entries.append({
            "id": scryfall_id,
            "name": name,
            "set": str(set_code).upper(),
            "rarity": str(rarity).capitalize(),
            "tcg_id": tcg_id,
            "hash": phash,
            "_hash_int": hash_int,
            "collector_number": str(col_num) if col_num else None,
        })

    (
        name_index,
        set_index,
        set_collector_index,
        set_codes,
        multiface_names,
        multiface_alias_index,
        indexed_entries,
    ) = build_local_catalog_indexes(entries)
    cards_by_name.update(name_index)
    cards_by_set.update(set_index)
    cards_by_set_collector.update(set_collector_index)
    all_card_sets.update(set_codes)
    all_multiface_names.update(multiface_names)
    multiface_name_by_alias.update(multiface_alias_index)
    all_hashes_flat.extend(indexed_entries)
    all_card_names.extend(name_index.keys())
    print(
        f"Indexed {len(all_hashes_flat)} total card printings across "
        f"{len(all_card_names)} unique names and {len(all_card_sets)} sets."
    )

    if os.path.exists(PRICE_FILE):
        print("Loading TCGplayer offline prices...")
        try:
            with open(PRICE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            for item in data.get("results", []):
                pid_raw = item.get("productId")
                if not pid_raw:
                    continue
                try:
                    pid = str(int(float(pid_raw)))
                except (TypeError, ValueError):
                    continue
                tcg_prices.setdefault(pid, {"normal": None, "foil": None})
                subtype = str(item.get("subTypeName", "")).lower()
                price = item.get("marketPrice") or item.get("midPrice") or item.get("lowPrice")
                if price is None:
                    continue
                if "foil" in subtype or "etched" in subtype:
                    if tcg_prices[pid]["foil"] is None:
                        tcg_prices[pid]["foil"] = price
                else:
                    if tcg_prices[pid]["normal"] is None:
                        tcg_prices[pid]["normal"] = price
            print(f"Loaded {len(tcg_prices)} offline prices.")
        except Exception as exc:
            print(f"[!] Could not load {PRICE_FILE}: {_safe_exception_message(exc)}")
    else:
        print("Note: tcg_prices.json not found; prices will show as N/A.")
    return True


def build_printing_scan_hashes(bgr_card_crop):
    """Build a few whole-card pHashes compatible with the catalog's stored hashes.

    The captured frame has already been perspective-corrected by the desktop
    card detector. Small insets tolerate a narrow border/sleeve margin without
    turning every possible crop into another chance match.
    """
    if bgr_card_crop is None or not getattr(bgr_card_crop, "size", 0):
        return []
    height, width = bgr_card_crop.shape[:2]
    if height < 2 or width < 2:
        return []
    hashes = []
    for inset in (0.0, 0.02, 0.04):
        dy = int(height * inset)
        dx = int(width * inset)
        region = bgr_card_crop[dy:height - dy, dx:width - dx]
        if region.size == 0:
            continue
        rgb = cv2.cvtColor(region, cv2.COLOR_BGR2RGB)
        hashes.append(imagehash.phash(Image.fromarray(rgb)))
    return hashes


def score_printing_candidates(scan_hashes, cards):
    """Return the best whole-card pHash distance for each local printing."""
    if not scan_hashes or not cards:
        return {}

    usable = [
        card for card in cards
        if isinstance(card, dict) and card.get("id") and card.get("hash") is not None
    ]
    if not usable:
        return {}

    scan_values = [_phash_to_int(value) for value in scan_hashes]
    catalog_values = [card.get("_hash_int") for card in usable]
    if all(value is not None for value in scan_values) and all(
        isinstance(value, int) for value in catalog_values
    ):
        distances = hamming_distance_matrix(scan_values, catalog_values)
        best_distances = distances.min(axis=0)
        return {
            str(card["id"]): max(0, min(64, int(best_distances[index])))
            for index, card in enumerate(usable)
        }

    # Compatibility path for older/custom card dictionaries without the packed hash index.
    scores = {}
    for card in usable:
        try:
            distance = min(int(scan_hash - card["hash"]) for scan_hash in scan_hashes)
        except Exception:
            continue
        scores[str(card["id"])] = max(0, min(64, distance))
    return scores


# ----------------- Hybrid Identification -----------------
def draw_wrapped_text(frame, text, origin, font_scale, color, thickness=3, max_width=None, line_gap=1.25):
    """Draw readable status text, wrapping long messages instead of shrinking the font."""
    if not text:
        return
    if max_width is None:
        max_width = frame.shape[1] - origin[0] - 40

    font = cv2.FONT_HERSHEY_SIMPLEX
    words = str(text).split()
    lines = []
    current = ""

    for word in words:
        trial = word if not current else f"{current} {word}"
        width = cv2.getTextSize(trial, font, font_scale, thickness)[0][0]
        if current and width > max_width:
            lines.append(current)
            current = word
        else:
            current = trial
    if current:
        lines.append(current)

    x, y = origin
    line_height = max(1, int(cv2.getTextSize("Ag", font, font_scale, thickness)[0][1] * line_gap))
    for line in lines:
        cv2.putText(frame, line, (x, y), font, font_scale, color, thickness, cv2.LINE_AA)
        y += line_height
    return y



def _normalize_ocr_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower()).strip()


def _title_ocr_variants(bgr_card_crop):
    """Build small, title-focused OCR variants without changing the saved crop.

    The card title can sit lower than expected when the detector includes a
    sleeve lip, and mana symbols at the right edge can confuse OCR. Try a
    name-only window first, then a full-width fallback, each enlarged 2x.
    """
    h, w = bgr_card_crop.shape[:2]
    if h < 8 or w < 8:
        return []

    y1 = max(0, min(h, int(round(h * 0.01))))
    y2 = max(y1 + 1, min(h, int(round(h * 0.23))))
    regions = [
        ("name-focused", int(round(w * 0.015)), int(round(w * 0.88))),
        ("full-title", int(round(w * 0.01)), int(round(w * 0.99))),
    ]
    variants = []
    for label, x1, x2 in regions:
        x1 = max(0, min(w - 1, x1))
        x2 = max(x1 + 1, min(w, x2))
        crop = bgr_card_crop[y1:y2, x1:x2]
        if crop.size == 0:
            continue

        enlarged = cv2.resize(
            crop, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC
        )
        variants.append((f"{label}-color-2x", enlarged))

        if label == "name-focused":
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            clahe = cv2.createCLAHE(
                clipLimit=2.0, tileGridSize=(4, 4)
            ).apply(gray)
            clahe_big = cv2.resize(
                clahe, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC
            )
            variants.append(("name-focused-clahe-2x", clahe_big))
            otsu = cv2.threshold(
                clahe_big, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU
            )[1]
            variants.append(("name-focused-otsu-2x", otsu))
    return variants


def _read_split_face_title(bgr_card_crop, current_best):
    """Read sideways split-card / Room door names as a guarded OCR fallback.

    Split-style layouts keep one physical printing but rotate each face's text
    within the overall card frame. Try both 90-degree orientations and inspect
    individual OCR text lines. A result is eligible only when that face name
    aliases to a catalog printing whose canonical name contains "//".
    """
    if reader is None or bgr_card_crop is None or not getattr(bgr_card_crop, "size", 0):
        return None

    split_best = ("", 0.0, "")
    rotations = (
        ("clockwise", cv2.ROTATE_90_CLOCKWISE),
        ("counterclockwise", cv2.ROTATE_90_COUNTERCLOCKWISE),
    )

    for direction, rotation_code in rotations:
        rotated = cv2.rotate(bgr_card_crop, rotation_code)
        height, width = rotated.shape[:2]
        scale = min(1.8, max(1.0, 1100.0 / max(width, 1)))
        if scale > 1.0:
            rotated = cv2.resize(
                rotated, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC
            )

        try:
            raw_parts = reader.readtext(rotated, detail=0)
        except Exception as exc:
            debug_event("ocr.split_failed",direction=direction,exception=type(exc).__name__)
            continue

        # Keep OCR detections separate. Joining the rules text to a short door
        # name makes fuzzy matching less reliable.
        text_candidates = [
            _normalize_ocr_text(part)
            for part in raw_parts
            if _normalize_ocr_text(part)
        ]
        if raw_parts:
            joined = _normalize_ocr_text(" ".join(str(part) for part in raw_parts))
            if joined:
                text_candidates.append(joined)

        for text in text_candidates:
            try:
                matches = process.extract(
                    text, all_card_names, scorer=fuzz.WRatio, limit=4
                )
            except Exception as exc:
                debug_event("ocr.split_match_failed",exception=type(exc).__name__)
                continue

            for matched_name, score, *_rest in matches:
                score = float(score)
                face_alias = str(matched_name).casefold()
                canonical_face_name = multiface_name_by_alias.get(face_alias)
                if canonical_face_name is None:
                    # Compatibility for tests/embedders that populate cards_by_name
                    # directly instead of using load_local_data()'s index builder.
                    canonical_face_name = next(
                        (
                            str(entry.get("name") or "")
                            for entry in cards_by_name.get(face_alias, [])
                            if "//" in str(entry.get("name") or "")
                        ),
                        None,
                    )
                if not canonical_face_name:
                    continue

                candidate = (str(matched_name), score, text)
                if (
                    candidate[1] > split_best[1]
                    or (
                        candidate[1] == split_best[1]
                        and len(candidate[2]) > len(split_best[2])
                    )
                ):
                    split_best = candidate

        debug_event("ocr.split_result",direction=direction,lines=len(text_candidates),score=split_best[1])
        if split_best[1] >= 97.0:
            break

    minimum_score = max(78.0, float(current_best[1] or 0.0) + 2.0)
    if split_best[1] >= minimum_score:
        canonical = multiface_name_by_alias.get(split_best[0].casefold())
        if not canonical:
            canonical = next(
                (
                    str(entry.get("name") or "")
                    for entry in cards_by_name.get(split_best[0].casefold(), [])
                    if "//" in str(entry.get("name") or "")
                ),
                split_best[0],
            )
        debug_event("ocr.split_matched",score=split_best[1])
        return split_best
    return None


def _read_best_title(bgr_card_crop):
    """Read the title with focused, enlarged OCR and a wider fallback.

    EasyOCR performs poorly when the name is only a few pixels high or when
    mana symbols share the text line. Variants are tried from the cleanest
    name-only crop to a full-width title strip. Expensive alternatives stop
    as soon as a high-confidence catalog name is found.
    """
    best = ("", 0.0, "")
    if reader is None:
        return best
    for label, variant in _title_ocr_variants(bgr_card_crop):
        try:
            raw_parts = reader.readtext(variant, detail=0)
            text = _normalize_ocr_text(" ".join(
                str(part) for part in raw_parts if str(part).strip()
            ))
        except Exception as exc:
            debug_event("ocr.title_failed",exception=type(exc).__name__)
            continue

        if not text:
            debug_event("ocr.title_empty",width=int(variant.shape[1]),height=int(variant.shape[0]))
            continue

        matches = process.extract(
            text, all_card_names, scorer=fuzz.WRatio, limit=4
        )
        if matches:
            candidate = (matches[0][0], float(matches[0][1]), text)
        else:
            candidate = ("", 0.0, text)

        debug_event("ocr.title_result",width=int(variant.shape[1]),height=int(variant.shape[0]),score=candidate[1])
        if (
            candidate[1] > best[1]
            or (candidate[1] == best[1] and len(candidate[2]) > len(best[2]))
        ):
            best = candidate
        if best[1] >= 96.0:
            break

    # If standard title OCR has not already identified a multi-face card,
    # inspect rotated split/Room face text. The fallback only accepts a face
    # alias that maps to a canonical "//" catalog name, so ordinary cards and
    # Battles keep their existing OCR path.
    already_multiface = (
        str(best[0] or "").casefold() in multiface_name_by_alias
    )
    if best[1] < 97.0 and not already_multiface:
        split_candidate = _read_split_face_title(bgr_card_crop, best)
        if split_candidate is not None and split_candidate[1] > best[1]:
            best = split_candidate

    debug_event("ocr.title_final",score=best[1])
    return best


def _read_scryfall_cache() -> dict:
    try:
        with open(SCRYFALL_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_scryfall_cache(cache: dict) -> None:
    try:
        with open(SCRYFALL_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, separators=(",", ":"))
    except OSError as exc:
        print(f"[SCRYFALL] Could not write cache: {_safe_exception_message(exc)}")


def _scryfall_exact_name_prints(name: str) -> list[dict]:
    if not SCRYFALL_LOOKUP_ENABLED or not name:
        return []
    key = _normalize_ocr_text(name)
    cache = _read_scryfall_cache()
    cached = cache.get(key)
    if isinstance(cached, list):
        return cached

    headers = {"User-Agent": SCRYFALL_USER_AGENT, "Accept": "application/json"}

    def search_printings(card_name):
        return requests.get(
            "https://api.scryfall.com/cards/search",
            params={"q": f'name:"{card_name}"', "unique": "prints", "order": "released"},
            headers=headers,
            timeout=SCRYFALL_TIMEOUT,
        )

    try:
        response = search_printings(key)
        if response.status_code == 404:
            # OCR punctuation can differ from Scryfall's canonical card name.
            fuzzy = requests.get(
                "https://api.scryfall.com/cards/named",
                params={"fuzzy": key},
                headers=headers,
                timeout=SCRYFALL_TIMEOUT,
            )
            fuzzy.raise_for_status()
            canonical_name = fuzzy.json().get("name")
            if not canonical_name:
                raise RuntimeError("Scryfall fuzzy lookup returned no card name.")
            print(
                f"[SCRYFALL] Exact lookup missed '{key}'; "
                f"fuzzy match resolved to '{canonical_name}'."
            )
            response = search_printings(canonical_name)

        response.raise_for_status()
        data = response.json()
        prints = []
        for card in data.get("data", []):
            image_metadata = scryfall_printing_image_metadata(card)
            prints.append({
                "id": card.get("id"),
                "name": card.get("name"),
                "set": str(card.get("set") or "").upper(),
                "collector_number": str(card.get("collector_number") or ""),
                "tcg_id": card.get("tcgplayer_id"),
                "finishes": card.get("finishes") if isinstance(card.get("finishes"), list) else [],
                "image_url": image_metadata["image_url"],
                "image_faces": image_metadata["image_faces"],
                "rarity": str(card.get("rarity") or "?").capitalize(),
                "layout": image_metadata["layout"],
                "face_names": image_metadata["face_names"],
            })
        cache[key] = prints
        _write_scryfall_cache(cache)
        return prints
    except Exception as exc:
        print(f"[SCRYFALL] Name lookup failed for '{name}': {_safe_exception_message(exc)}")
        return []



def _scryfall_exact_set_collector_print(set_code: str, collector_number: str, expected_name: str = ""):
    """Fetch one exact Scryfall printing by its set code and collector number.

    This avoids name-search pagination for common cards such as basic lands.
    The OCR name is checked before returning the result so a bad set/number
    guess cannot silently select a different card.
    """
    if not SCRYFALL_LOOKUP_ENABLED or not set_code or not collector_number:
        return None

    from urllib.parse import quote

    code = str(set_code or "").strip().lower()
    number = str(collector_number or "").strip()
    if not re.fullmatch(r"[a-z0-9]{2,5}", code) or not re.fullmatch(r"[0-9a-zA-Z][0-9a-zA-Z./-]*", number):
        return None

    url = (
        "https://api.scryfall.com/cards/"
        f"{quote(code, safe='')}/{quote(number, safe='')}"
    )
    headers = {"User-Agent": SCRYFALL_USER_AGENT, "Accept": "application/json"}
    try:
        response = requests.get(url, headers=headers, timeout=SCRYFALL_TIMEOUT)
        response.raise_for_status()
        card = response.json()
        card_name = str(card.get("name") or "").strip()

        def compact_name(value):
            return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())

        if expected_name and compact_name(card_name) != compact_name(expected_name):
            print(
                f"[SCRYFALL] Exact {code.upper()} #{number} is '{card_name}', "
                f"not OCR name '{expected_name}'; rejecting printing."
            )
            return None

        image_metadata = scryfall_printing_image_metadata(card)
        return {
            "id": card.get("id"),
            "name": card_name,
            "set": str(card.get("set") or code).upper(),
            "collector_number": str(card.get("collector_number") or number),
            "tcg_id": card.get("tcgplayer_id"),
            "finishes": card.get("finishes") if isinstance(card.get("finishes"), list) else [],
            "image_url": image_metadata["image_url"],
            "image_faces": image_metadata["image_faces"],
            "rarity": str(card.get("rarity") or "?").capitalize(),
            "layout": image_metadata["layout"],
            "face_names": image_metadata["face_names"],
        }
    except Exception as exc:
        print(f"[SCRYFALL] Exact set/collector lookup failed for {code.upper()} #{number}: {_safe_exception_message(exc)}")
        return None


def _scryfall_image_hash(url: str):
    cache = _read_scryfall_cache()
    # Image cache is stored separately to avoid mixing list payloads.
    image_cache_path = SCRYFALL_CACHE_FILE + ".images"
    try:
        with open(image_cache_path, "r", encoding="utf-8") as f:
            image_cache = json.load(f)
    except (OSError, json.JSONDecodeError):
        image_cache = {}
    if url in image_cache:
        try:
            return imagehash.hex_to_hash(image_cache[url])
        except Exception:
            pass
    try:
        r = requests.get(url, headers={"User-Agent": SCRYFALL_USER_AGENT}, timeout=SCRYFALL_TIMEOUT)
        r.raise_for_status()
        img = Image.open(BytesIO(r.content)).convert("RGB")
        ph = imagehash.phash(img)
        image_cache[url] = str(ph)
        with open(image_cache_path, "w", encoding="utf-8") as f:
            json.dump(image_cache, f, separators=(",", ":"))
        return ph
    except Exception:
        return None


def resolve_remote_by_name_set_number(bgr_card_crop, scanned_name: str, detected_sets: list[str], detected_collector_num: str | None):
    """Last-resort exact-name resolution through Scryfall.

    A result is only returned when set/collector or image evidence gives us a
    sufficiently specific printing. This prevents a generic card-name match
    from silently picking the wrong reprint.
    """
    prints = _scryfall_exact_name_prints(scanned_name)
    if not prints:
        return None
    normalized_sets = {str(x).lower() for x in detected_sets}
    target_num = str(detected_collector_num or "").lstrip("0").lower()

    def cn_norm(c):
        return str(c.get("collector_number") or "").lstrip("0").lower()

    # Strongest: exact set + collector number.
    exact = [c for c in prints if normalized_sets and str(c.get("set", "")).lower() in normalized_sets and target_num and cn_norm(c) == target_num]
    if len(exact) == 1:
        return exact[0]
    if exact:
        prints = exact

    # If a set code alone yields one printing, it is sufficiently specific.
    if normalized_sets:
        by_set = [c for c in prints if str(c.get("set", "")).lower() in normalized_sets]
        if len(by_set) == 1:
            return by_set[0]
        if by_set:
            prints = by_set

    # A collector number can also be unique for a card name.
    if target_num:
        by_num = [c for c in prints if cn_norm(c) == target_num]
        if len(by_num) == 1:
            return by_num[0]
        if by_num:
            prints = by_num

    if len(prints) == 1:
        return prints[0]

    # Multiple exact-name printings: use image evidence if available.
    h, w = bgr_card_crop.shape[:2]
    region = bgr_card_crop[int(h*0.14):int(h*0.82), int(w*0.08):int(w*0.92)]
    if region.size:
        scan_hash = imagehash.phash(Image.fromarray(cv2.cvtColor(region, cv2.COLOR_BGR2RGB)))
        scored = []
        for card in prints[:20]:
            url = card.get("image_url")
            if not url:
                continue
            ref_hash = _scryfall_image_hash(url)
            if ref_hash is not None:
                scored.append((scan_hash - ref_hash, card))
        if scored:
            scored.sort(key=lambda x: x[0])
            best_dist, best_card = scored[0]
            second_dist = scored[1][0] if len(scored) > 1 else 999
            # Require a useful margin when image matching among reprints.
            if best_dist <= 18 and (second_dist - best_dist >= 2 or len(scored) == 1):
                return best_card
    return None


def _guess_artist_from_metadata(raw_text: str, words: list[str]) -> str | None:
    """Best-effort extraction of the printed artist from the bottom metadata line."""
    text = _normalize_ocr_text(raw_text).replace("/", " ")
    if not text:
        return None
    tokens = text.split()
    # Language codes commonly precede the artist on the bottom line.
    language_tokens = {"en", "de", "fr", "es", "it", "pt", "ja", "jp", "ko", "ru", "cs", "ph", "cn", "zhs", "zht"}
    start = None
    for i, tok in enumerate(tokens):
        if tok in language_tokens:
            start = i + 1
    if start is None:
        return None
    stop_words = {
        "wizards", "coast", "inc", "inc.", "llc", "hasbro", "copyright", "tm", "©",
    }
    artist_tokens = []
    for tok in tokens[start:]:
        if tok in stop_words or re.search(r"\d", tok):
            break
        if tok in {"the"} and not artist_tokens:
            continue
        artist_tokens.append(tok)
        if len(artist_tokens) >= 5:
            break
    if not artist_tokens:
        return None
    artist = " ".join(artist_tokens).strip(" -")
    return artist or None


def _read_metadata_fallback(bgr_card_crop):
    """A second, targeted OCR pass for tiny collector/set/artist text.

    Only called for ambiguous title matches when the first metadata pass failed
    to produce a useful set or collector number. The crop is enlarged and
    contrast-normalized so basic lands and older cards have a better chance of
    yielding the printed metadata without making every scan slower.
    """
    if reader is None:
        return "", None
    h, w = bgr_card_crop.shape[:2]
    y1, y2 = int(h * 0.89), int(h * 0.999)
    x1, x2 = int(w * 0.03), int(w * 0.99)
    crop = bgr_card_crop[y1:y2, x1:x2]
    if crop.size == 0:
        return "", None
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    big = cv2.resize(clahe, None, fx=5.0, fy=5.0, interpolation=cv2.INTER_CUBIC)
    try:
        results = reader.readtext(big, detail=0)
        raw = " ".join(results).lower()
    except Exception as exc:
        print(f"[OCR META] fallback failed: {_safe_exception_message(exc)}")
        return "", None
    clean = re.sub(r"[^a-z0-9/ -]", " ", raw)
    clean = re.sub(r"\s+", " ", clean).strip()
    words = clean.split()
    artist = _guess_artist_from_metadata(clean, words)
    print(f"[*] Metadata OCR fallback saw: '{clean}'" + (f" · artist='{artist}'" if artist else ""))
    return clean, artist


def _scryfall_name_artist_prints(name: str, artist: str) -> list[dict]:
    """Small cached Scryfall query used only when local metadata is ambiguous."""
    name = _normalize_ocr_text(name)
    artist = " ".join(str(artist or "").split())
    if not SCRYFALL_LOOKUP_ENABLED or not name or not artist:
        return []
    cache_key = f"artist::{name}::{artist.casefold()}"
    cache = _read_scryfall_cache()
    cached = cache.get(cache_key)
    if isinstance(cached, list):
        return cached
    headers = {"User-Agent": SCRYFALL_USER_AGENT, "Accept": "application/json"}
    try:
        response = requests.get(
            "https://api.scryfall.com/cards/search",
            params={"q": f'name:"{name}" artist:"{artist}"', "unique": "prints", "order": "released"},
            headers=headers,
            timeout=SCRYFALL_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
        prints = []
        for card in data.get("data", []):
            prints.append({
                "id": card.get("id"),
                "name": card.get("name"),
                "set": str(card.get("set") or "").upper(),
                "collector_number": str(card.get("collector_number") or ""),
                "tcg_id": card.get("tcgplayer_id"),
                "artist": card.get("artist") or "",
                "finishes": card.get("finishes") if isinstance(card.get("finishes"), list) else [],
                **scryfall_printing_image_metadata(card),
            })
        cache[cache_key] = prints
        _write_scryfall_cache(cache)
        return prints
    except Exception as exc:
        print(f"[SCRYFALL] Name+artist lookup failed for '{name}' / '{artist}': {_safe_exception_message(exc)}")
        return []

def identify_card_hybrid(bgr_card_crop, is_foil_mode):
    """Identify a card using title OCR first, then set/collector, then image hashes.

    Important safety rule: never allow a Set/Collector OCR hit to override a strong
    card-name OCR match with a different card name. This prevents collisions such as
    Genesis Ultimatum (SPG #106) being replaced by another card that happens to be
    TDM #106.
    """
    h, w = bgr_card_crop.shape[:2]

    title_score = 0.0
    candidate_printings = []
    scanned_name = ""
    global LAST_OCR_NAME_GUESS, LAST_OCR_NAME_SCORE
    global LAST_OCR_SET_GUESS, LAST_OCR_COLLECTOR_GUESS
    LAST_OCR_SET_GUESS = ""
    LAST_OCR_COLLECTOR_GUESS = ""
    best_name, title_score, best_ocr = _read_best_title(bgr_card_crop)
    scanned_name = best_ocr or _normalize_ocr_text(best_name)
    best_printings = cards_by_name.get(str(best_name or "").strip().lower(), [])
    canonical_guess = (
        str(best_printings[0].get("name") or "").strip()
        if best_printings else ""
    )
    LAST_OCR_NAME_GUESS = canonical_guess or str(best_ocr or best_name or "").strip().title()
    LAST_OCR_NAME_SCORE = float(title_score or 0.0)
    if scanned_name:
        if best_ocr and best_ocr != scanned_name and title_score >= 90:
            scanned_name = best_ocr
        if best_name and title_score >= 74:
            # Gather a small family of near-equal title matches so a slightly
            # misspelled OCR string does not eliminate the correct printing.
            near = process.extract(scanned_name, all_card_names, scorer=fuzz.WRatio, limit=8)
            threshold = max(72.0, title_score - 10.0)
            candidate_by_id = {}
            for item in near:
                name_choice, score = item[0], float(item[1])
                if score < threshold:
                    continue
                for printing in cards_by_name.get(str(name_choice).casefold(), []):
                    printing_id = str(printing.get("id") or "").strip()
                    key = printing_id or (
                        str(printing.get("name") or "").casefold(),
                        str(printing.get("set") or "").casefold(),
                        str(printing.get("collector_number") or "").casefold(),
                    )
                    candidate_by_id.setdefault(key, printing)
            candidate_printings = list(candidate_by_id.values())
            if not candidate_printings:
                candidate_printings = list(cards_by_name.get(best_name, []))
            print(f"[OCR] '{scanned_name}' -> '{best_name}' ({title_score:.1f}%)")
        else:
            print(f"[OCR] '{scanned_name}' best candidate '{best_name}' only ({title_score:.1f}%), using broader matching.")

    # Read the lower edge on every scan so the review UI can show the OCR's
    # best set and collector guesses even when the card name is unique. The
    # footer is a small targeted crop; these guesses are evidence for review,
    # not proof of a printing.
    raw_bottom_text = ""
    clean_bottom_text = ""
    words = []
    detected_sets = []
    detected_collector_num = None
    detected_artist = None
    unique_sets = all_card_sets

    if h > 0 and w > 0:
        bottom_y1, bottom_y2 = int(h * 0.87), int(h * 0.998)
        bottom_x1, bottom_x2 = int(w * 0.01), int(w * 0.99)
        bottom_crop = bgr_card_crop[bottom_y1:bottom_y2, bottom_x1:bottom_x2]
        bh, bw = bottom_crop.shape[:2]
        if bw > 0 and bh > 0:
            scale = max(1.0, 700.0 / bw)
            big_bottom = cv2.resize(bottom_crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        else:
            big_bottom = bottom_crop
        if reader is None:
            bottom_results = []
        else:
            try:
                bottom_results = reader.readtext(big_bottom, detail=0)
            except Exception as exc:
                print(f"[OCR META] footer OCR failed; continuing with title/image matching: {_safe_exception_message(exc)}")
                bottom_results = []
        raw_bottom_text = " ".join(bottom_results).lower()
        clean_bottom_text = re.sub(r"[^a-z0-9/ -]", " ", raw_bottom_text)
        clean_bottom_text = re.sub(r"\s+", " ", clean_bottom_text).strip()
        words = clean_bottom_text.split()
        print(f"[*] Bottom OCR saw: '{clean_bottom_text}'")

        for word in words:
            if word in unique_sets and word not in detected_sets:
                detected_sets.append(word)
        detected_collector_num = parse_collector_number(words, raw_bottom_text)
        detected_artist = _guess_artist_from_metadata(clean_bottom_text, words)

        # Basic lands and a few promo/secret-lair layouts can defeat the first
        # tiny-text pass. Only pay for the enhanced OCR fallback when a large
        # printing family has yielded neither a set nor a collector number.
        # One reliable footer field already narrows the candidate family enough
        # for the indexed matching and visual scorer to finish the scan.
        if len(candidate_printings) > 8 and not detected_sets and not detected_collector_num:
            meta_text, meta_artist = _read_metadata_fallback(bgr_card_crop)
            if meta_text:
                raw_bottom_text = f"{raw_bottom_text} {meta_text}".strip()
                clean_bottom_text = meta_text
                words = clean_bottom_text.split()
                detected_collector_num = parse_collector_number(words, clean_bottom_text) or detected_collector_num
                if meta_artist:
                    detected_artist = meta_artist
                for word in words:
                    if word in unique_sets and word not in detected_sets:
                        detected_sets.append(word)

        # Export the best OCR-only guesses for the desktop review panel. These
        # are kept separate from any printing selected by image/catalog matching.
        LAST_OCR_SET_GUESS = str(detected_sets[0]).upper() if detected_sets else ""
        LAST_OCR_COLLECTOR_GUESS = str(detected_collector_num or "").strip()

        if detected_artist:
            print(f"[*] Detected artist: '{detected_artist}'")

    candidate_sets = {str(c["set"]).lower() for c in candidate_printings}
    # SPG cards are frequently described by the printed TDM set line plus the
    # words 'Special Guest'. Treat that phrase as evidence for SPG.
    if {"special", "guest"}.issubset(set(words)) and "spg" in candidate_sets and "spg" not in detected_sets:
        detected_sets.append("spg")

    detected_rarities = []
    if "m" in words or "mythic" in words:
        detected_rarities.append("Mythic")
    if "r" in words or "rare" in words:
        detected_rarities.append("Rare")
    if "u" in words or "uncommon" in words:
        detected_rarities.append("Uncommon")
    if "c" in words or "common" in words:
        detected_rarities.append("Common")

    original_title_candidates = list(candidate_printings)

    if detected_sets:
        print(f"[*] Extracted Set Code(s): {detected_sets}")

    # 1) Strongest disambiguation: exact collector number inside the OCR name candidates.
    #    This is intentionally done BEFORE any global set/collector lookup.
    if candidate_printings and detected_collector_num:
        number_matches = []
        for c in candidate_printings:
            rank = _collector_match_rank(c.get("collector_number"), detected_collector_num)
            if rank >= 0:
                number_matches.append((rank, c))

        if detected_sets:
            allowed_sets = {str(x).lower() for x in detected_sets}
            number_matches = [(rank, c) for rank, c in number_matches if str(c["set"]).lower() in allowed_sets]

        if number_matches:
            best_rank = max(rank for rank, _ in number_matches)
            best = [c for rank, c in number_matches if rank == best_rank]
            if len(best) == 1:
                print(f"[LOCAL SUCCESS] Exact Name/Set/Collector: {best[0]['name']} [{best[0]['set']} #{detected_collector_num}]")
                return best[0]

    # 2) Narrow title candidates by any set codes that were successfully read.
    if candidate_printings and detected_sets:
        set_pool = [c for c in candidate_printings if str(c["set"]).lower() in set(detected_sets)]
        if set_pool:
            candidate_printings = set_pool

    # 3) If we have a title match, perform exact Set/Collector ONLY inside those
    #    title candidates. Never use a different card merely because its set/number matches.
    if candidate_printings and detected_sets and detected_collector_num:
        target_num = detected_collector_num.lstrip("0") or "0"
        exact_matches = [
            c for c in candidate_printings
            if str(c["set"]).lower() in set(detected_sets)
            and c.get("collector_number")
            and str(c["collector_number"]).lower().lstrip("0") == target_num.lower()
        ]
        if len(exact_matches) == 1:
            print(f"[LOCAL SUCCESS] Exact Name/Set/Collector: {exact_matches[0]['name']} [{exact_matches[0]['set']} #{detected_collector_num}]")
            return exact_matches[0]

    global_pool = all_hashes_flat
    if detected_sets:
        # OCR set hints narrow directly to those sets instead of scanning every
        # printing in the full catalog on each card capture.
        global_pool = [
            printing
            for set_code in dict.fromkeys(str(value).casefold() for value in detected_sets)
            for printing in cards_by_set.get(set_code, [])
        ]
        if detected_rarities:
            rarity_pool = [c for c in global_pool if c["rarity"] in detected_rarities]
            if rarity_pool:
                global_pool = rarity_pool

    # If OCR title was uncertain, an exact global Set/Collector match can still help,
    # but only when its card name agrees strongly with the title OCR. This blocks the
    # previous false positive where Genesis Ultimatum became Equilibrium Adept.
    if detected_sets and detected_collector_num and (not original_title_candidates or title_score < 78):
        target_set = detected_sets[0]
        target_num = detected_collector_num.lstrip("0") or "0"
        ranked = []
        target_collector = _normalize_collector_number(detected_collector_num)
        exact_indexed = cards_by_set_collector.get(
            (target_set.casefold(), target_collector), []
        )
        # The index covers exact numeric/SET-prefixed forms. If it misses, scan
        # only this set to retain the lower-priority promotional-prefix rules.
        set_candidates = exact_indexed or cards_by_set.get(target_set.casefold(), [])
        for c in set_candidates:
            rank = _collector_match_rank(c.get("collector_number"), detected_collector_num)
            if rank >= 0:
                name_score = fuzz.WRatio(scanned_name, str(c["name"]).lower()) if scanned_name else 0
                ranked.append((rank, name_score, c))
        if ranked:
            ranked.sort(key=lambda x: (x[0], x[1]), reverse=True)
            best_rank, best_name_score, best_card = ranked[0]
            tied = [x for x in ranked if x[0] == best_rank and x[1] == best_name_score]
            if (not scanned_name or best_name_score >= 82) and (len(tied) == 1 or best_rank >= 100):
                print(f"[LOCAL SUCCESS] Verified Set/Collector: {best_card['name']} [{target_set} #{detected_collector_num}]")
                return best_card
            print(f"[SAFE MATCH] Could not uniquely verify Set/Collector {target_set} #{detected_collector_num} against OCR '{scanned_name}'.")

    # For highly ambiguous common names, artist metadata is much more useful
    # than a loose image-hash winner. If OCR found an artist but not enough
    # local metadata to uniquely identify a printing, use one cached Scryfall
    # name+artist query as a guarded resolver.
    if detected_artist and (not detected_sets or not detected_collector_num) and scanned_name:
        remote_artist_prints = _scryfall_name_artist_prints(scanned_name, detected_artist)
        if detected_sets:
            remote_artist_prints = [c for c in remote_artist_prints if str(c.get("set", "")).lower() in set(detected_sets)] or remote_artist_prints
        if detected_collector_num:
            target_num = detected_collector_num.lstrip("0") or "0"
            remote_exact_num = [c for c in remote_artist_prints if str(c.get("collector_number", "")).lstrip("0") == target_num]
            if len(remote_exact_num) == 1:
                print(f"[REMOTE MATCH] Name+artist+collector resolved: {remote_exact_num[0].get('name')} [{remote_exact_num[0].get('set')} #{remote_exact_num[0].get('collector_number')}]")
                return remote_exact_num[0]
        if len(remote_artist_prints) == 1:
            print(f"[REMOTE MATCH] Name+artist resolved: {remote_artist_prints[0].get('name')} [{remote_artist_prints[0].get('set')} #{remote_artist_prints[0].get('collector_number')}]")
            return remote_artist_prints[0]

    pool_to_search = candidate_printings if candidate_printings else global_pool
    if not pool_to_search:
        pool_to_search = all_hashes_flat
    if len(pool_to_search) == 1:
        return pool_to_search[0]

    # Consistency-weighted image matching. The older matcher used the minimum
    # distance across four hashes, so one accidentally similar crop could beat
    # the correct printing. Here a good candidate must be consistently close
    # across three art-focused crops. This is both faster and less prone to
    # false positives between visually similar reprints.
    regions = [
        (int(h * 0.14), int(h * 0.58), int(w * 0.08), int(w * 0.92)),
        (int(h * 0.18), int(h * 0.72), int(w * 0.10), int(w * 0.90)),
        (int(h * 0.10), int(h * 0.52), int(w * 0.05), int(w * 0.95)),
    ]
    hashes = [
        imagehash.phash(Image.fromarray(cv2.cvtColor(bgr_card_crop[y1:y2, x1:x2], cv2.COLOR_BGR2RGB)))
        for y1, y2, x1, x2 in regions
    ]

    max_dist = 26 if candidate_printings and title_score >= 88 else (24 if candidate_printings else 8)
    valid_matches = []
    packed_catalog_hashes = [item.get("_hash_int") for item in pool_to_search]
    packed_scan_hashes = [_phash_to_int(value) for value in hashes]
    if (
        all(isinstance(value, int) for value in packed_catalog_hashes)
        and all(value is not None for value in packed_scan_hashes)
    ):
        distance_matrix = hamming_distance_matrix(
            packed_scan_hashes, packed_catalog_hashes
        )
        ordered_distances = np.sort(distance_matrix, axis=0)
        best_distances = ordered_distances[0]
        combined_distances = (
            best_distances.astype(np.float32) * 0.50
            + ordered_distances[1].astype(np.float32) * 0.30
            + ordered_distances[2].astype(np.float32) * 0.20
        )
        valid_indexes = np.flatnonzero(
            (best_distances <= max_dist)
            & (combined_distances <= max_dist)
        )
        valid_matches = [
            (
                float(combined_distances[index]),
                [int(value) for value in ordered_distances[:, index]],
                pool_to_search[int(index)],
            )
            for index in valid_indexes
        ]
    else:
        # Compatibility path for cards supplied by older caches or tests that
        # do not carry the packed 64-bit hash prepared by load_local_data().
        for item in pool_to_search:
            distances = sorted(hh - item["hash"] for hh in hashes)
            combined = (distances[0] * 0.50) + (distances[1] * 0.30) + (distances[2] * 0.20)
            if distances[0] <= max_dist and combined <= max_dist:
                valid_matches.append((combined, distances, item))
    if not valid_matches:
        # Local image hashes can be stale or missing for some printings.
        # Fall back to an exact-name Scryfall lookup rather than guessing a
        # different card by set/collector alone.
        remote = resolve_remote_by_name_set_number(
            bgr_card_crop, scanned_name, detected_sets, detected_collector_num
        ) if scanned_name and title_score >= 90 else None
        if remote:
            print(f"[REMOTE MATCH] Exact-name Scryfall resolution: {remote.get('name')} [{str(remote.get('set') or '').upper()} #{remote.get('collector_number','?')}]" )
            return remote
        return None

    valid_matches.sort(key=lambda x: (x[0], -fuzz.WRatio(scanned_name, str(x[2]["name"]).lower()) if scanned_name else 0))
    best_score = valid_matches[0][0]
    tied = [m[2] for m in valid_matches if m[0] == best_score]

    # Prefer a name-consistent tie before price/finish heuristics.
    if scanned_name and len(tied) > 1:
        tied.sort(key=lambda x: fuzz.WRatio(scanned_name, str(x["name"]).lower()), reverse=True)
        best_name_score = fuzz.WRatio(scanned_name, str(tied[0]["name"]).lower())
        name_ties = [c for c in tied if fuzz.WRatio(scanned_name, str(c["name"]).lower()) == best_name_score]
        tied = name_ties or tied

    if len(tied) > 1:
        for candidate in tied:
            tcg_raw = candidate.get("tcg_id")
            tid = None
            if tcg_raw:
                try:
                    tid = str(int(float(tcg_raw)))
                except (TypeError, ValueError):
                    pass
            p = tcg_prices.get(tid, {})
            if is_foil_mode and p.get("foil") is not None:
                return candidate
            if not is_foil_mode and p.get("normal") is not None:
                return candidate
    return tied[0]
