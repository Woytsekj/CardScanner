"""Optional Cloudflare Turnstile verification for unauthenticated forms.

Turnstile is an extra layer on top of the existing rate limits and password
checks. When it is enabled, every protected request must carry a token that the
server verified through Cloudflare Siteverify; anything else fails closed.

This module has no Flask dependency. The HTTP call is isolated in ``_post`` so
tests can mock Siteverify without touching the network.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Mapping

import requests

log = logging.getLogger("cardscanner.turnstile")

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
SCRIPT_URL = "https://challenges.cloudflare.com/turnstile/v0/api.js"
FORM_FIELD = "cf-turnstile-response"
MAX_TOKEN_LENGTH = 2048  # Cloudflare documents this as the maximum.
REPLAY_TTL_SECONDS = 600  # Tokens expire after 300s; keep the memory twice as long.
REPLAY_CACHE_MAX = 10_000

# Reason codes are for audit logs and tests. They never include tokens or secrets.
OK = "ok"
DISABLED = "disabled"
MISSING = "missing_token"
MALFORMED = "malformed_token"
REPLAYED = "replayed_token"
REJECTED = "rejected"
HOSTNAME_MISMATCH = "hostname_mismatch"
ACTION_MISMATCH = "action_mismatch"
PROVIDER_ERROR = "provider_error"


@dataclass(frozen=True)
class Result:
    ok: bool
    reason: str


@dataclass
class Config:
    enabled: bool = False
    site_key: str = ""
    secret_key: str = field(default="", repr=False)  # never printed
    expected_hostnames: frozenset = frozenset()
    timeout: float = 5.0

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Config":
        def get(name: str) -> str:
            return str(env.get(name, "") or "").strip()

        enabled = get("TURNSTILE_ENABLED").lower() not in {"", "0", "false", "no", "off"}
        hosts = frozenset(h.strip().lower() for h in get("TURNSTILE_EXPECTED_HOSTNAME").split(",") if h.strip())
        try:
            timeout = min(30.0, max(1.0, float(get("TURNSTILE_TIMEOUT") or 5)))
        except ValueError:
            timeout = 5.0
        config = cls(enabled, get("TURNSTILE_SITE_KEY"), get("TURNSTILE_SECRET_KEY"), hosts, timeout)
        config.validate()
        return config

    def validate(self) -> None:
        """Fail fast at startup instead of locking everyone out at sign-in."""
        if self.enabled and not (self.site_key and self.secret_key):
            raise RuntimeError(
                "TURNSTILE_ENABLED is on but TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY "
                "are not both set. Set them, or set TURNSTILE_ENABLED=0."
            )


class _ReplayCache:
    """Remembers token hashes so one token can never pass twice in this process.

    Cloudflare also rejects duplicates; this is a second, local layer. Only a
    hash is kept, never the token.
    """

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def claim(self, token: str, now: float | None = None) -> bool:
        """Return False if the token was already claimed."""
        now = time.time() if now is None else now
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._lock:
            if len(self._seen) >= REPLAY_CACHE_MAX:
                self._seen = {k: v for k, v in self._seen.items() if v > now}
                if len(self._seen) >= REPLAY_CACHE_MAX:
                    self._seen.clear()  # bounded memory; Cloudflare still rejects duplicates
            expires = self._seen.get(digest)
            if expires and expires > now:
                return False
            self._seen[digest] = now + REPLAY_TTL_SECONDS
            return True


REPLAY_CACHE = _ReplayCache()


def _post(url: str, data: dict, timeout: float):
    return requests.post(url, data=data, timeout=timeout)


def verify(config: Config, token: str | None, *, action: str, remote_ip: str = "") -> Result:
    """Verify one token. Anything short of a clean success is a failure."""
    if not config.enabled:
        return Result(True, DISABLED)
    token = str(token or "").strip()
    if not token:
        return Result(False, MISSING)
    if len(token) > MAX_TOKEN_LENGTH:
        return Result(False, MALFORMED)
    if not REPLAY_CACHE.claim(token):
        return Result(False, REPLAYED)

    payload = {"secret": config.secret_key, "response": token}
    if remote_ip and remote_ip != "unknown":
        payload["remoteip"] = remote_ip
    try:
        response = _post(SITEVERIFY_URL, payload, config.timeout)
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("unexpected Siteverify response")
    except (requests.RequestException, ValueError) as exc:
        # Type only: exception text from requests can echo request details.
        log.warning("Turnstile Siteverify unavailable (%s); request denied", type(exc).__name__)
        return Result(False, PROVIDER_ERROR)

    if body.get("success") is not True:
        codes = body.get("error-codes")
        safe = [str(c)[:64] for c in codes[:5]] if isinstance(codes, list) else []
        if "internal-error" in safe:
            log.warning("Turnstile Siteverify internal error; request denied")
            return Result(False, PROVIDER_ERROR)
        if "invalid-input-secret" in safe or "missing-input-secret" in safe:
            log.error("Turnstile rejected the configured secret key; check TURNSTILE_SECRET_KEY")
        return Result(False, REJECTED)
    if config.expected_hostnames and str(body.get("hostname") or "").lower() not in config.expected_hostnames:
        return Result(False, HOSTNAME_MISMATCH)
    if str(body.get("action") or "") != action:
        return Result(False, ACTION_MISMATCH)
    return Result(True, OK)
