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
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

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


def use_recovery_code(
    code: str, hashes: list[str], key: bytes | tuple[bytes, ...]
) -> list[str] | None:
    """Spend a code using the current key or a legacy key supplied for compatibility."""
    keys = (key,) if isinstance(key, bytes) else tuple(key)
    candidates = tuple(hash_recovery_code(code, item) for item in keys)
    remaining, found = [], False
    for stored in hashes:
        matches = [hmac.compare_digest(stored, candidate) for candidate in candidates]
        if not found and any(matches):
            found = True
            continue
        remaining.append(stored)
    return remaining if found else None


# ------------------------------------------------------- secret encryption at rest
_SECRET_TOKEN_V2_PREFIX = "mfa2:"
_LEGACY_KDF_PREFIX = b"cardscanner-mfa-v1|"


def _derive(material: str, purpose: bytes) -> bytes:
    """Derive a purpose-specific key from high-entropy deployment key material."""
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"cardscanner-mfa-v2",
        info=b"cardscanner-mfa-v2|" + purpose,
    ).derive(material.encode("utf-8"))


def _legacy_derive(material: str, purpose: bytes) -> bytes:
    """Reproduce the original v1 key only for existing ciphertext and recovery hashes.

    MFA_ENCRYPTION_KEY and SESSION_SECRET are deployment-generated application
    secrets, not user passwords. New data uses HKDF above. This v1 derivation
    remains solely so existing enrolled accounts and unused recovery codes keep
    working after the upgrade.
    """
    # Legacy v1 data needs these exact bytes; changing the KDF breaks old ciphertext and recovery verifiers.
    # Inputs are high-entropy deployment secrets (MFA_ENCRYPTION_KEY / SESSION_SECRET), never user passwords.
    # All newly written MFA data uses purpose-separated HKDF-SHA256 v2 keys.
    # codeql[py/weak-sensitive-data-hashing] Narrow compatibility exception: reproduce existing v1 records and retained backup data.
    return hashlib.sha256(_LEGACY_KDF_PREFIX + purpose + b"|" + material.encode("utf-8")).digest()


def recovery_key(material: str) -> bytes:
    """Return the current key for newly generated recovery-code hashes."""
    return _derive(material, b"recovery")


def recovery_keys(material: str) -> tuple[bytes, ...]:
    """Return current and legacy keys so previously issued recovery codes still work."""
    return (recovery_key(material), _legacy_derive(material, b"recovery"))


def _fernet_for_key(key: bytes) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(key))


def _fernet(material: str) -> Fernet:
    return _fernet_for_key(_derive(material, b"secret"))


def _legacy_fernet(material: str) -> Fernet:
    return _fernet_for_key(_legacy_derive(material, b"secret"))


def encrypt_secret(secret: str, material: str) -> str:
    """Encrypt with the versioned v2 key derivation."""
    token = _fernet(material).encrypt(secret.encode("ascii")).decode("ascii")
    return _SECRET_TOKEN_V2_PREFIX + token


def decrypt_secret(token: str, material: str) -> str | None:
    """Decrypt v2 tokens and retain read compatibility with unprefixed v1 tokens."""
    value = str(token or "")
    try:
        if value.startswith(_SECRET_TOKEN_V2_PREFIX):
            cipher = _fernet(material)
            value = value[len(_SECRET_TOKEN_V2_PREFIX):]
        else:
            cipher = _legacy_fernet(material)
        return cipher.decrypt(value.encode("ascii")).decode("ascii")
    except (InvalidToken, ValueError, TypeError):
        return None
