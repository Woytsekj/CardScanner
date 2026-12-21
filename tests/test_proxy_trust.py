"""Reverse-proxy header trust and origin checks. SQLite temp data only."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

_IMPORT_DATA_DIR = tempfile.mkdtemp(prefix="cardscanner-proxy-test-import-")
os.environ.setdefault("DATA_DIR", _IMPORT_DATA_DIR)
os.environ["REQUIRE_LOGIN"] = "1"
os.environ["SESSION_SECRET"] = "unit-test-session-secret-0123456789-this-is-not-production"
os.environ.setdefault("ADMIN_USERNAME", "ci-admin")
os.environ.setdefault("ADMIN_PASSWORD", "unit-test-admin-password-0123456789")
os.environ["TRUSTED_HOSTS"] = "cards.example.test,localhost,127.0.0.1"
os.environ["LOCAL_HOSTS"] = "localhost,127.0.0.1"
os.environ["PUBLIC_HOSTNAME"] = "cards.example.test"

import app as app_module  # noqa: E402
import proxy_trust  # noqa: E402


def echo_app(environ, start_response):
    body = "{}|{}|{}".format(
        environ.get("REMOTE_ADDR"), environ.get("wsgi.url_scheme"), environ.get("HTTP_X_FORWARDED_HOST")
    ).encode()
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [body]


def call(middleware, peer, headers):
    from werkzeug.test import Client

    client = Client(middleware)
    environ = {"REMOTE_ADDR": peer}
    resp = client.get("/", headers=headers, environ_overrides=environ)
    return resp.get_data(as_text=True).split("|")


class ParseTests(unittest.TestCase):
    def test_blank_uses_loopback_and_private_defaults(self):
        nets = proxy_trust.parse_trusted_proxies("")
        self.assertTrue(proxy_trust.is_trusted_peer("127.0.0.1", nets))
        self.assertTrue(proxy_trust.is_trusted_peer("192.168.1.5", nets))
        self.assertTrue(proxy_trust.is_trusted_peer("172.18.0.1", nets))
        self.assertTrue(proxy_trust.is_trusted_peer("::1", nets))
        self.assertFalse(proxy_trust.is_trusted_peer("203.0.113.9", nets))
        self.assertFalse(proxy_trust.is_trusted_peer("2001:db8::1", nets))

    def test_exact_address_and_none(self):
        nets = proxy_trust.parse_trusted_proxies("192.0.2.10")
        self.assertTrue(proxy_trust.is_trusted_peer("192.0.2.10", nets))
        self.assertFalse(proxy_trust.is_trusted_peer("192.0.2.11", nets))
        self.assertFalse(proxy_trust.is_trusted_peer("127.0.0.1", nets))
        self.assertEqual(proxy_trust.parse_trusted_proxies("none"), [])

    def test_typo_is_an_error_not_silent(self):
        with self.assertRaises(ValueError):
            proxy_trust.parse_trusted_proxies("192.0.2.10, not-an-ip")

    def test_garbage_peer_is_untrusted(self):
        nets = proxy_trust.parse_trusted_proxies("")
        self.assertFalse(proxy_trust.is_trusted_peer("", nets))
        self.assertFalse(proxy_trust.is_trusted_peer(None, nets))
        self.assertFalse(proxy_trust.is_trusted_peer("nonsense", nets))

    def test_ipv4_mapped_ipv6_peer_matches_its_ipv4_rule(self):
        nets = proxy_trust.parse_trusted_proxies("192.0.2.10")
        self.assertTrue(proxy_trust.is_trusted_peer("::ffff:192.0.2.10", nets))


class MiddlewareTests(unittest.TestCase):
    def setUp(self):
        nets = proxy_trust.parse_trusted_proxies("192.0.2.10")
        self.mw = proxy_trust.TrustedProxyFix(echo_app, nets)
        self.spoof = {
            "X-Forwarded-For": "198.51.100.77",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "evil.example",
        }

    def test_untrusted_peer_cannot_spoof_ip_scheme_or_host(self):
        addr, scheme, host = call(self.mw, "203.0.113.50", self.spoof)
        self.assertEqual(addr, "203.0.113.50")
        self.assertEqual(scheme, "http")
        self.assertEqual(host, "None")

    def test_trusted_peer_ip_and_scheme_are_honoured(self):
        addr, scheme, _ = call(self.mw, "192.0.2.10", self.spoof)
        self.assertEqual(addr, "198.51.100.77")
        self.assertEqual(scheme, "https")

    def test_forwarded_host_is_never_trusted_even_from_the_proxy(self):
        _, _, host = call(self.mw, "192.0.2.10", self.spoof)
        # ProxyFix with x_host=0 leaves the header untouched but unused; Host stays as sent.
        from werkzeug.test import Client

        def host_app(environ, start_response):
            start_response("200 OK", [])
            return [environ["HTTP_HOST"].encode()]

        mw = proxy_trust.TrustedProxyFix(host_app, proxy_trust.parse_trusted_proxies("192.0.2.10"))
        resp = Client(mw).get("/", headers=self.spoof, environ_overrides={"REMOTE_ADDR": "192.0.2.10"})
        self.assertEqual(resp.get_data(as_text=True), "localhost")

    def test_only_last_hop_is_used_so_client_supplied_prefix_is_ignored(self):
        headers = {"X-Forwarded-For": "6.6.6.6, 198.51.100.77"}
        addr, _, _ = call(self.mw, "192.0.2.10", headers)
        self.assertEqual(addr, "198.51.100.77")


class AppOriginTests(unittest.TestCase):
    def setUp(self):
        # app may already have been imported by another test module, so pin the
        # host allow-list here instead of relying on import-time environment.
        patcher = mock.patch.object(
            app_module, "TRUSTED_HOSTS", {"cards.example.test", "localhost", "127.0.0.1"}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = app_module.app.test_client()

    def test_unknown_host_header_is_rejected(self):
        for host in ("evil.example", "cards.example.test.evil.example"):
            resp = self.client.get("/login", headers={"Host": host})
            self.assertEqual(resp.status_code, 400, host)

    def test_spoofed_forwarded_host_does_not_change_host_check(self):
        resp = self.client.get("/login", headers={"Host": "evil.example", "X-Forwarded-Host": "cards.example.test"})
        self.assertEqual(resp.status_code, 400)

    def test_spoofed_forwarded_proto_from_public_peer_gets_no_hsts_or_secure_cookie(self):
        with mock.patch.object(app_module, "PUBLIC_HTTPS", True):
            resp = self.client.get(
                "/login",
                headers={"Host": "cards.example.test", "X-Forwarded-Proto": "https"},
                environ_overrides={"REMOTE_ADDR": "203.0.113.50"},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("Strict-Transport-Security", resp.headers)
        for cookie in resp.headers.getlist("Set-Cookie"):
            self.assertNotIn("Secure", cookie)

    def test_https_via_trusted_proxy_gets_hsts_and_secure_cookie(self):
        with mock.patch.object(app_module, "PUBLIC_HTTPS", True):
            resp = self.client.get(
                "/login",
                headers={"Host": "cards.example.test", "X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.77"},
                environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("max-age", resp.headers.get("Strict-Transport-Security", ""))
        cookies = resp.headers.getlist("Set-Cookie")
        self.assertTrue(cookies)
        for cookie in cookies:
            self.assertIn("Secure", cookie)
            self.assertIn("HttpOnly", cookie)

    def test_plain_http_lan_access_still_works_without_secure_cookie(self):
        resp = self.client.get("/login", headers={"Host": "localhost"}, environ_overrides={"REMOTE_ADDR": "192.168.1.20"})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("Strict-Transport-Security", resp.headers)


if __name__ == "__main__":
    unittest.main()
