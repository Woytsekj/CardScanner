"""Narrow trust for reverse-proxy headers (X-Forwarded-For / X-Forwarded-Proto).

Forwarded headers are only believed when the direct TCP peer (REMOTE_ADDR) is
one of the configured trusted proxies. Anyone else connecting straight to the
app can send any header they like, so those headers are discarded for them.
X-Forwarded-Host and X-Forwarded-Prefix are never trusted, so the Host
allow-list cannot be bypassed.
"""
from __future__ import annotations

import ipaddress
from typing import Iterable

from werkzeug.middleware.proxy_fix import ProxyFix

# Loopback, RFC1918 (incl. default Docker bridges), IPv6 unique-local/link-local.
DEFAULT_TRUSTED_PROXIES = (
    "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7,fe80::/10"
)

FORWARDED_ENVIRON_KEYS = (
    "HTTP_X_FORWARDED_FOR",
    "HTTP_X_FORWARDED_PROTO",
    "HTTP_X_FORWARDED_HOST",
    "HTTP_X_FORWARDED_PORT",
    "HTTP_X_FORWARDED_PREFIX",
    "HTTP_FORWARDED",
    "HTTP_X_REAL_IP",
)


def parse_trusted_proxies(value: str | None) -> list:
    """Parse a comma-separated list of IPs/CIDRs. Blank means the defaults.

    The word ``none`` trusts no proxy at all. Invalid entries raise ValueError
    so a typo cannot silently widen or narrow trust.
    """
    text = (value or "").strip()
    if not text:
        text = DEFAULT_TRUSTED_PROXIES
    if text.lower() == "none":
        return []
    networks = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError as exc:
            raise ValueError(f"Invalid TRUSTED_PROXIES entry {part!r}: {exc}") from exc
    return networks


def is_trusted_peer(peer: str | None, networks: Iterable) -> bool:
    if not peer:
        return False
    try:
        addr = ipaddress.ip_address(peer.strip())
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr.version == net.version and addr in net for net in networks)


class TrustedProxyFix:
    """WSGI middleware applying ProxyFix only for trusted direct peers."""

    def __init__(self, wsgi_app, networks, x_for: int = 1, x_proto: int = 1):
        self.wsgi_app = wsgi_app
        self.networks = list(networks)
        self._fixed = ProxyFix(wsgi_app, x_for=x_for, x_proto=x_proto, x_host=0, x_port=0, x_prefix=0)

    def __call__(self, environ, start_response):
        if is_trusted_peer(environ.get("REMOTE_ADDR"), self.networks):
            return self._fixed(environ, start_response)
        for key in FORWARDED_ENVIRON_KEYS:
            environ.pop(key, None)
        return self.wsgi_app(environ, start_response)
