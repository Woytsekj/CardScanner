"""Two-step login helpers: time-based one-time codes (TOTP, RFC 6238).

Pure functions only. Nothing here touches the database or Flask, so it can be
tested on its own. Codes are the 6-digit values shown by authenticator apps
(Google Authenticator, Authy, 1Password, Bitwarden, ...).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import struct
import time
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken

PERIOD_SECONDS = 30
DIGITS = 6
# Accept the previous and next 30-second step to tolerate small clock drift.
DRIFT_STEPS = 1
RECOVERY_CODE_COUNT = 10
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I


def new_secret() -> str:
    """Return a new random 160-bit shared secret, base32 encoded."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _hotp(secret: str, counter: int) -> str:
    padded = secret.upper() + "=" * (-len(secret) % 8)
    key = base64.b32decode(padded, casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** DIGITS)).zfill(DIGITS)


def counter_for(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // PERIOD_SECONDS)


def code_at(secret: str, now: float | None = None) -> str:
    """The code an authenticator app shows right now (used by tests)."""
    return _hotp(secret, counter_for(now))


def normalize_code(value: str) -> str:
    return re.sub(r"[\s-]", "", str(value or ""))


def verify_totp(secret: str, code: str, last_counter: int = 0, now: float | None = None) -> int | None:
    """Return the matched time-step counter, or None if the code is not valid.

    A step at or before ``last_counter`` is rejected so a code that was already
    used (or one older than the last used) can never be replayed.
    """
    code = normalize_code(code)
    if len(code) != DIGITS or not code.isdigit():
        return None
    current = counter_for(now)
    matched = None
    for step in range(current - DRIFT_STEPS, current + DRIFT_STEPS + 1):
        # Compare every candidate in constant time; do not stop at the first hit.
        if hmac.compare_digest(_hotp(secret, step), code) and step > int(last_counter or 0):
            matched = step
    return matched


def provisioning_uri(secret: str, username: str, issuer: str) -> str:
    label = quote(f"{issuer}:{username}", safe="")
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer, safe='')}"
        f"&algorithm=SHA1&digits={DIGITS}&period={PERIOD_SECONDS}"
    )


def qr_svg(data: str) -> str:
    """Render ``data`` as an inline SVG QR code (no external service involved)."""
    import io

    import segno

    out = io.BytesIO()
    segno.make(data, error="m").save(
        out, kind="svg", scale=5, border=2, dark="#000000", light="#ffffff",
        xmldecl=False, svgns=True, nl=False, omitsize=True,
    )
    return out.getvalue().decode("utf-8")


# ---------------------------------------------------------------- recovery codes
def new_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    codes = []
    for _ in range(count):
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(10))
        codes.append(f"{raw[:5]}-{raw[5:]}")
    return codes


def normalize_recovery_code(value: str) -> str:
    return re.sub(r"[\s-]", "", str(value or "")).upper()


def looks_like_recovery_code(value: str) -> bool:
    return len(normalize_recovery_code(value)) == 10 and not normalize_code(value).isdigit()


def hash_recovery_code(code: str, key: bytes) -> str:
    return hmac.new(key, normalize_recovery_code(code).encode("utf-8"), hashlib.sha256).hexdigest()


def use_recovery_code(code: str, hashes: list[str], key: bytes) -> list[str] | None:
    """Return the hashes left after spending ``code``, or None if it is not valid."""
    candidate = hash_recovery_code(code, key)
    remaining, found = [], False
    for stored in hashes:
        if not found and hmac.compare_digest(stored, candidate):
            found = True
            continue
        remaining.append(stored)
    return remaining if found else None


# ------------------------------------------------------- secret encryption at rest
def _derive(material: str, purpose: bytes) -> bytes:
    return hashlib.sha256(b"cardscanner-mfa-v1|" + purpose + b"|" + material.encode("utf-8")).digest()


def recovery_key(material: str) -> bytes:
    return _derive(material, b"recovery")


def _fernet(material: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(_derive(material, b"secret")))


def encrypt_secret(secret: str, material: str) -> str:
    return _fernet(material).encrypt(secret.encode("ascii")).decode("ascii")


def decrypt_secret(token: str, material: str) -> str | None:
    try:
        return _fernet(material).decrypt(str(token).encode("ascii")).decode("ascii")
    except (InvalidToken, ValueError):
        return None
