# Deployment & Security Guide (`rss-distill`)

This guide covers running `rss-distill` behind HTTPS on a home NAS or server—specifically **Synology DSM Reverse Proxy + Let's Encrypt + DDNS**—and safely migrating existing accounts to **Passkeys / TOTP 2FA**.

---

## 1. Security Model Overview

- **Container hardening**: `docker-compose.yml` binds the web UI to `127.0.0.1:8080` only, runs as non-root `appuser` with `read_only: true`, `cap_drop: ["ALL"]`, `no-new-privileges:true`, a `noexec,nosuid` `/tmp` tmpfs, and memory/CPU/PID limits.
- **Proxy trust**: `auth.trust_proxy_headers: true` only trusts `X-Forwarded-Proto` / `X-Forwarded-Host` / `X-Forwarded-For` from peers in `auth.trusted_proxies` (`127.0.0.1`, `::1`, `172.16.0.0/12`).
- **CSRF & origin pinning**: Setting `auth.public_origin` (e.g., `https://rss.example.synology.me`) pins the canonical external origin for CSRF `Origin`/`Referer` checks, `Secure` cookies, and WebAuthn Passkeys.
- **SSRF egress guard**: Outbound feed/article/image fetches validate resolved IPs and block private, loopback, link-local, and reserved address ranges (including across redirects).
- **Rate limiting**: Login and MFA endpoints are rate-limited per client IP (`auth.login_rate_limit_per_minute`, default `10`).
- **Standalone PWA (Android WebAPK)**: Installing `rss-distill` as a standalone app registers `/sw.js` at scope `/` and requires a valid **HTTPS** origin (same secure-context requirement as WebAuthn Passkeys). Plain `http://` LAN URLs cannot install as WebAPKs.

---

## 2. Synology DSM Reverse Proxy + HTTPS Setup

### Step 1: Configure DDNS
1. Open **Control Panel → External Access → DDNS**.
2. Click **Add**, choose **Synology** (or your DNS provider), and register a hostname (e.g. `rss.example.synology.me` or `mynas.synology.me` with a subdomain).
3. Verify the status shows **Normal** and points to your WAN IP.

### Step 2: Forward Port 443 on Your Router
1. In your router's port-forwarding settings, forward **external TCP port `443`** to **your Synology NAS LAN IP on TCP port `443`**.
2. Do **not** expose port `8080` on the router. Keep `127.0.0.1:8080:8080` bound only to loopback on the NAS.
3. Temporarily forward **TCP port `80`** only if needed during Let's Encrypt HTTP-01 certificate issuance (or use Synology DDNS which handles renewal automatically).

### Step 3: Create the Reverse Proxy Rule in DSM
1. Open **Control Panel → Login Portal → Advanced → Reverse Proxy**.
2. Click **Create** and configure:
   - **Reverse Proxy Name**: `rss-distill`
   - **Source**:
     - Protocol: `HTTPS`
     - Hostname: `rss.example.synology.me` (your DDNS/domain hostname)
     - Port: `443`
     - Enable **HSTS** (optional; `rss-distill` also emits HSTS on HTTPS requests).
   - **Destination**:
     - Protocol: `HTTP`
     - Hostname: `127.0.0.1` (or `localhost`)
     - Port: `8080`
3. Under the **Custom Header** tab, click **Create → WebSocket** (adds `Upgrade` / `Connection` headers if needed) and ensure DSM forwards `X-Forwarded-Proto`, `X-Forwarded-Host`, and `X-Forwarded-For` (DSM includes these by default).

### Step 4: Issue & Assign a Let's Encrypt Certificate
1. Open **Control Panel → Security → Certificate**.
2. Click **Add → Add a new certificate → Get a certificate from Let's Encrypt**.
3. Enter your domain (`rss.example.synology.me`) and email, then complete issuance.
4. Click **Settings** (in the Certificate tab) and assign the new certificate to the `rss.example.synology.me` reverse proxy entry.

### Step 5: Enable DSM Firewall & Auto-Block
1. Open **Control Panel → Security → Firewall**:
   - Enable the firewall.
   - Allow **TCP `443`** from your desired source regions/IPs (and LAN access for local management).
   - Deny all other unsolicited inbound WAN traffic.
2. Open **Control Panel → Security → Protection**:
   - Enable **Auto Block** (e.g., 5–10 failed attempts within 5 minutes) to block brute-force scanners at the NAS edge.

---

## 3. Configure `config/config.yaml` for Your Public Origin

In `config/config.yaml`, set `auth.public_origin` to your exact HTTPS URL (no trailing slash, no path):

```yaml
auth:
  trust_proxy_headers: true
  trusted_proxies: ["127.0.0.1", "::1", "172.16.0.0/12"]
  public_origin: "https://rss.example.synology.me"
  require_mfa: false
  webauthn_rp_name: "RSS Distill"
  login_rate_limit_per_minute: 10
```

> **Note:** If you host Synology DSM Reverse Proxy in a separate Docker network or custom bridge IP outside `172.16.0.0/12`, add that proxy IP/CIDR to `auth.trusted_proxies`.

Start or restart the container:

```bash
docker compose up -d --build
docker compose ps
```

---

## 4. Migrating Existing Accounts to 2FA (Passkeys & TOTP)

`rss-distill` defaults to `auth.require_mfa: false` so existing password-only accounts are **not locked out** when you upgrade or enable HTTPS:

1. **Keep `require_mfa: false` during rollout** and sign in over your HTTPS URL (`https://rss.example.synology.me`).
   - WebAuthn **Passkeys require a secure context (`https://`)** and a matching hostname (`auth.public_origin` / `auth.webauthn_rp_id`).
2. **Enroll Passkeys and/or TOTP** in **Settings → Security**:
   - **Passkey**: Register a platform authenticator (Touch ID, Face ID, Windows Hello) or hardware security key.
   - **TOTP**: Scan the QR code / secret with your authenticator app and verify a 6-digit code.
3. **Verify every active user has enrolled** at least one MFA factor (admins can check user status in **Settings → Users** or via `rss-distill auth list-users`).
4. **Enforce MFA globally** once all accounts are enrolled:
   - Set `auth.require_mfa: true` in `config/config.yaml` and restart the container (`docker compose up -d`).
   - If a user loses their authenticator, an admin can reset TOTP via the CLI:
     ```bash
     docker compose exec -T rss-distill rss-distill auth reset-totp --email user@example.com
     ```
