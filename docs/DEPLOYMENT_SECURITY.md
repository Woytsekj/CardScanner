# Deployment security: reverse proxy and origin hardening

All addresses below are documentation placeholders (`192.0.2.0/24`, `198.51.100.0/24`, `cards.example.com`). Substitute your own values. Do not commit real addresses, tokens or credentials.

## Request path

```
Browser ──HTTPS──▶ Cloudflare ──▶ Nginx Proxy Manager (NPM) ──HTTP──▶ CardScanner :5000
                   (edge, TLS)     (own VM or host, TLS origin)       (backend, private LAN only)
```

Alternative with Cloudflare Tunnel: `Cloudflare ──▶ cloudflared (same host or LAN) ──▶ CardScanner :5000`.

The backend speaks plain HTTP, so everything the app learns about the real client (address, HTTPS or not) arrives in headers set by the proxy. Those headers are only believable if they come from the proxy.

## What the app trusts

| Header | Behaviour |
| --- | --- |
| `X-Forwarded-For` | Used for the client address (login rate limits) **only** when the direct TCP peer is in `TRUSTED_PROXIES`; the last hop is used, so values the client prepends are ignored. |
| `X-Forwarded-Proto` | Used for HTTPS detection (Secure cookies, HSTS) **only** from a trusted peer. |
| `X-Forwarded-Host`, `-Port`, `-Prefix`, `Forwarded`, `X-Real-IP` | Never trusted. |
| `Host` | Must match `TRUSTED_HOSTS` / `PUBLIC_HOSTNAME` / `LOCAL_HOSTS`, otherwise `400`. |

From any peer that is **not** in `TRUSTED_PROXIES`, all forwarded headers are discarded, so a direct client cannot spoof its address or claim HTTPS.

### `TRUSTED_PROXIES`

Comma-separated IPs or CIDRs. `none` trusts no proxy. A typo stops the app from starting rather than silently changing trust.

- **Blank (default):** loopback, RFC 1918 private ranges (includes default Docker bridges), IPv6 unique-local/link-local. Existing deployments keep working, and clients on the public internet can never spoof. **A device on your own LAN could still spoof its address** because LAN ranges are trusted.
- **Recommended:** set it to the proxy's exact address, e.g. `TRUSTED_PROXIES=192.0.2.10`.
- With Docker's port publishing the app may see the Docker gateway (for example `172.x.0.1`) instead of the proxy. If real client addresses look wrong, check what peer the app sees and include that address.

## Binding and firewall

`WEB_BIND_ADDRESS=0.0.0.0` publishes the port on every interface, including any public one. It is only acceptable when a firewall limits TCP/5000. Pick the narrowest option that fits:

| Layout | `WEB_BIND_ADDRESS` | Notes |
| --- | --- | --- |
| Proxy/cloudflared on the **same host** | `127.0.0.1` | Nothing else can reach the port. |
| Proxy on a **separate VM** (NPM) | the host's private LAN address | `127.0.0.1` would make the app unreachable from the proxy. Do not use `0.0.0.0` unless the firewall below is in place. |
| LAN browsing over HTTP, no proxy | private LAN address | Allowed; see "HTTP on the LAN". |

Example host firewall for a backend at `192.0.2.20` with NPM at `192.0.2.10` and a trusted admin PC at `192.0.2.50` (ufw shown; use your platform's equivalent):

```
ufw default deny incoming
ufw allow from 192.0.2.10 to any port 5000 proto tcp   # NPM only
ufw allow from 192.0.2.50 to any port 5000 proto tcp   # optional: LAN testing
```

Docker publishes ports through its own iptables chains and can bypass `ufw`. Verify from another machine (checklist below) rather than trusting the rule listing, and prefer binding to a specific address. Restrict at the hypervisor or network firewall as well when you can.

Also: never create a router/WAN port-forward to the backend port, and give the proxy VM only the ports it needs (80/443 from Cloudflare).

## HTTPS, cookies and HSTS

When the request arrives through a trusted proxy with `X-Forwarded-Proto: https`:

- the session cookie is `Secure`, `HttpOnly`, `SameSite=Lax`;
- `Strict-Transport-Security` is sent (when `PUBLIC_HTTPS=1`).

Make sure NPM forwards the scheme (NPM does by default) and does not pass the browser's own `X-Forwarded-*` through unchecked from non-Cloudflare sources. If you want to be strict, allow only Cloudflare's published ranges to reach NPM.

## HTTP on the LAN

`http://<lan-address>:5000` keeps working for hosts in `LOCAL_HOSTS`: no Secure cookie and no HSTS are sent because the connection is not HTTPS, and the cookie is host-only so it is not reused on the public hostname. LAN HTTP is not encrypted; use it only on a network you trust. Public hostnames always require the proxy path above.

## Cloudflare Tunnel vs Cloudflare Access

- **Tunnel** gives you an outbound-only connection, so no inbound port needs opening. It does **not** authenticate anyone.
- **Access** (optional) adds an identity check in front of the hostname. It is an extra layer; CardScanner still requires its own sign-in (and two-step login for admins by default). Do not create bypass rules for `/scanner/mobile/` or `/api/scanner/mobile/*`. See `scanner-client/SERVER_INTEGRATION.md`.

## Manual production verification checklist

Run after any change to the proxy, firewall or compose file. Do these yourself on your deployment; nothing here is automated.

1. **Backend not public.** From a network outside your LAN (for example a phone on mobile data), `curl -m 5 http://<public-ip>:5000/` must time out or be refused. Also scan your public address for open ports.
2. **Backend reachable only from the proxy.** From the NPM VM, `curl -I http://192.0.2.20:5000/` succeeds. From any other LAN machine not in your allow-list it must fail.
3. **Host check.** `curl -I -H 'Host: evil.example' http://192.0.2.20:5000/` (from an allowed machine) returns `400`.
4. **No spoofing from outside the proxy.** From an allowed non-proxy machine, with `TRUSTED_PROXIES` set to the exact proxy address, `curl -I -H 'X-Forwarded-Proto: https' http://192.0.2.20:5000/login` must **not** return `Strict-Transport-Security` or a `Secure` cookie.
5. **HTTPS path.** `curl -sI https://cards.example.com/login` shows `Strict-Transport-Security`, and `Set-Cookie` includes `Secure; HttpOnly; SameSite=Lax`.
6. **Real client address.** Fail a login on purpose, then confirm in the logs/rate limit that the address is yours, not the proxy's.
7. **Access policy (if used).** An unauthenticated request to the public hostname is challenged by Cloudflare Access before reaching the app.
8. **Compose.** `docker compose ps` shows the port bound as you intended (`127.0.0.1:5000` or your LAN address), not `0.0.0.0:5000`, unless a firewall covers it.


## Cloudflare Turnstile (optional)

Turnstile adds a bot check to the sign-in form. It complements, and never replaces,
the password check, two-step login and login rate limits. Only `/login` is protected:
CardScanner has no public registration or password-reset form (accounts are created and
reset by administrators), and authenticated, scanner and inventory requests are never
challenged. Add the `turnstile.verify` call to any future public form.

> **Desktop scanner.** The desktop scanner signs in by posting to the same `/login` form
> and cannot complete a browser check. While Turnstile is enabled, its password sign-in is
> refused (it shows a message saying so). The mobile scanner page is unaffected because it
> runs in a browser session. If you rely on the desktop scanner, keep `TURNSTILE_ENABLED=0`
> until a separate scanner sign-in path exists.

**Setup**
1. In the Cloudflare dashboard create a Turnstile widget (mode **Managed**) for your hostname.
2. Set `TURNSTILE_ENABLED=1`, `TURNSTILE_SITE_KEY` (public) and `TURNSTILE_SECRET_KEY`
   (private) in the server environment. Optionally set `TURNSTILE_EXPECTED_HOSTNAME`.
3. Use a different widget and keys for development than for production. For local tests
   Cloudflare publishes dummy keys; do not use them in production.
4. Leave `TURNSTILE_ENABLED=0` to run without Cloudflare. Sign-in then needs no token.

**How it behaves**
- The server calls Siteverify for every submission, and rejects missing, invalid,
  expired, replayed, wrong-hostname or wrong-action (`login`) tokens.
- A Cloudflare timeout or error denies the sign-in. It is never skipped.
- A failed check is not counted as a failed password attempt, so it cannot lock an
  account. It is audited as `login_captcha_failed`.
- The app refuses to start if it is enabled without both keys.
- The page's Content-Security-Policy allows `challenges.cloudflare.com` only on the
  sign-in page, and only when enabled.

**Troubleshooting**
- "Verification failed" with no widget: an ad blocker or firewall is blocking
  `challenges.cloudflare.com`.
- Always failing: check the site key and secret belong to the same widget, the widget's
  hostname list includes your host, and the server can reach
  `challenges.cloudflare.com` over HTTPS (look for "Siteverify unavailable" in the logs).
- Each submission needs a fresh token; tokens last 5 minutes and work once, so reload
  the page if it sat open a long time.
