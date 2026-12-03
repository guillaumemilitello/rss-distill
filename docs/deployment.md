# Deployment Guide — Local `dev` & NAS / Home Server `prd`

This guide covers how to run `rss-distill` 24/7 in production (`prd`) on any Docker-capable NAS or Linux home server (Synology, TrueNAS, Unraid, Debian/Ubuntu, etc.) while continuing active development (`dev`) on your workstation.

---

## 1. Environment Separation (`dev` vs `prd`)

| Concern | Local `dev` (Workstation) | NAS / Home Server `prd` |
| :--- | :--- | :--- |
| **Compose file** | Repo root `docker-compose.yml` (builds locally) | `<APP_DIR>/compose.yaml` (runs pre-built image) |
| **Image** | `rss-distill:dev` | `ghcr.io/<owner>/<repo>:<git-sha>` (or `:latest`) |
| **Config (`/app/config`)** | `./config` (read-write) | `<APP_DIR>/config` (**read-write** for Settings UI) |
| **Database (`/app/data`)** | `./data/rss_distill.db` | `<APP_DIR>/data/rss_distill.db` |
| **Logs (`/app/logs`)** | `./logs` | `<APP_DIR>/logs` |
| **Secrets (`.env`)** | Local `.env` | `<APP_DIR>/.env` (separate `RSS_DISTILL_TOKEN`) |
| **Network binding** | `127.0.0.1:8080:8080` | `8080:8080` (LAN) or `127.0.0.1:8080:8080` behind a reverse proxy |

> **Tip:** Replace `<APP_DIR>` with your preferred Docker stack directory—for example `/opt/rss-distill` on standard Linux, `/srv/docker/rss-distill`, or `/volume1/docker/rss-distill` on Synology DSM.

**Key rule:** Code and tagged Docker images flow one way (`dev` → GitHub Actions → `prd`). Config, secrets, and SQLite state stay independent in each environment.

---

## 2. How Automated CI & Publishing Works

CI and releasing are split across two workflows:

1. **Pull requests & feature branches** ([`.github/workflows/ci.yml`](../.github/workflows/ci.yml)):
   - **`lint` & `test`** (in parallel): `ruff format --check`, `ruff check`, `mypy`, `lint-imports`, and `pytest --cov=rss_distill --cov-fail-under=90`.
   - **`build`** (`needs: [lint, test]`): Builds the `linux/amd64` Docker image and runs a live container smoke test (`/healthz` + `rss-distill status`).
2. **Pushes to `main`, `v*` tags, or manual dispatch** ([`.github/workflows/release.yml`](../.github/workflows/release.yml)):
   - Runs the full `ci.yml` pipeline (`lint` ∥ `test` → `build` + smoke test).
   - **`publish`** (`needs: ci`): Pushes `ghcr.io/<owner>/<repo>:<short-sha>` and `:latest` (plus `:<tag>` and a GitHub Release on `v*` tags) using the automatic `GITHUB_TOKEN`.

You never need to manually create version tags—every verified commit on `main` is automatically tested, smoke-tested in Docker, and published to GHCR.

---

## 3. One-Time NAS / Server Setup

SSH into your NAS or Linux server and complete these steps once.

### 3.1 Create directories
```bash
export APP_DIR=/opt/rss-distill   # e.g. /volume1/docker/rss-distill on Synology
mkdir -p "$APP_DIR"/{config,data,logs}
cd "$APP_DIR"
```

### 3.2 Create `.env`
Create `$APP_DIR/.env`:
```ini
GEMINI_API_KEY="your-gemini-api-key"
RSS_DISTILL_TOKEN="generate-a-long-random-secret"
```
> **Important:** `Dockerfile` sets `RSS_DISTILL__SERVER__HOST=0.0.0.0`, and the server refuses to start on a non-loopback host unless `RSS_DISTILL_TOKEN` is set. Generate a strong random token (for example: `openssl rand -hex 32`).

### 3.3 Provide `config/config.yaml`
Copy your production config into `$APP_DIR/config/config.yaml` (starting from `config/config.example.yaml` or your local `config/config.yaml`).

Because you can edit settings from the web UI, `/app/config` is mounted **read-write**. Changes saved in the Settings UI stay on the server and are never overwritten by image upgrades.

### 3.4 Authenticate Docker to GHCR (read-only)
If your repository is private, create a GitHub Personal Access Token (classic) with **only** the `read:packages` scope, then log in once on the server:
```bash
echo "<YOUR_READ_PACKAGES_PAT>" | docker login ghcr.io -u <github-username> --password-stdin
```

### 3.5 Create `$APP_DIR/compose.yaml`
```yaml
services:
  rss-distill:
    image: ghcr.io/<owner>/<repo>:${TAG:-latest}
    platform: linux/amd64
    container_name: rss-distill
    restart: unless-stopped
    ports:
      # Accessible on your LAN at http://<nas-ip>:8080
      # If you use an HTTPS reverse proxy on the same host, change to "127.0.0.1:8080:8080"
      - "8080:8080"
    env_file:
      - .env
    volumes:
      - ./config:/app/config
      - ./data:/app/data
      - ./logs:/app/logs
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:8080/healthz"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 15s
```

### 3.6 Fix volume permissions (`appuser`)
The container runs as non-root `appuser` (created in `Dockerfile`, typically UID/GID `999`). All three mounted directories (`config`, `data`, `logs`) must be writable by `appuser` so that:
- the Settings UI can save `config.yaml`,
- SQLite can write `rss_distill.db` and its `-wal` / `-shm` files,
- `supervisord` and all services can write logs.

Pull the image once, check the exact UID/GID, and apply ownership:
```bash
docker compose pull
docker compose run --rm --no-deps --entrypoint id rss-distill
# Example output: uid=999(appuser) gid=999(appuser)
sudo chown -R 999:999 "$APP_DIR"/{config,data,logs}
```

### 3.7 Set up passwordless SSH & Docker access (for 1-command deploys)
Keeping your NAS off the public internet and deploying from your workstation over LAN SSH is both fast and secure:

1. **Generate a dedicated `ed25519` SSH key on your workstation:**
   ```powershell
   ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\nas_deploy"
   ```
2. **Install the public key on the server:**
   ```bash
   mkdir -p ~/.ssh && chmod 700 ~/.ssh
   cat >> ~/.ssh/authorized_keys <<'EOF'
   <paste contents of nas_deploy.pub>
   EOF
   chmod 600 ~/.ssh/authorized_keys
   ```
3. **Restrict SSH in your firewall:** Allow port `22` **only from your LAN subnet** (or Tailscale/VPN) and never port-forward SSH on your router.
4. **Allow your SSH user to run `docker` without `sudo` prompts:**
   - Standard Linux:
     ```bash
     sudo usermod -aG docker "$USER"
     ```
     *(Log out and back in for the group change to apply.)*
   - Synology DSM (if `usermod` is unavailable):
     ```bash
     sudo synogroup --add docker "$USER"
     sudo chown root:docker /var/run/docker.sock
     ```
     *(Note: DSM may reset socket ownership on reboot; add a boot-up Triggered Task running `chown root:docker /var/run/docker.sock` as `root` if needed.)*

---

## 4. Optional: Migrate Existing Local Data

If you want `prd` to inherit your already-fetched feeds, history, and issues from `dev`:

1. **Stop the local container** so SQLite cleanly checkpoints its WAL journal:
   ```powershell
   docker compose down
   ```
2. **Copy `data/` and `config/config.yaml`** to the server:
   ```powershell
   scp data/rss_distill.db* <ssh-user>@<nas-ip>:<APP_DIR>/data/
   scp config/config.yaml <ssh-user>@<nas-ip>:<APP_DIR>/config/
   ```
3. **Re-apply ownership** on the server:
   ```bash
   sudo chown -R 999:999 "$APP_DIR"/{config,data,logs}
   ```

If you prefer a clean start, skip this section—the app creates a fresh `rss_distill.db` and runs all migrations automatically on startup.

---

## 5. Deploying from Your Workstation

### Configure `.env.nas` once (gitignored, never committed)
```powershell
Copy-Item .env.nas.example .env.nas
```
Edit `.env.nas` with your server IP, SSH username, SSH key path, and `NAS_DIR` (`<APP_DIR>`).

### Option A — Deploy Verified CI Build via GHCR (Recommended)
1. Push your tested changes to `main` and wait for the GitHub Actions `verify` + `publish` jobs to turn green.
2. Deploy to your NAS in one command:
   ```powershell
   .\scripts\deploy-nas.ps1
   ```
   This connects over SSH, backs up `data/rss_distill.db`, pulls the image matching your current `HEAD` commit from GHCR (`-Tag latest` also works if you are on another local branch), restarts the container, and prints `docker compose ps`.

### Option B — Direct Local Build over SSH (For testing uncommitted changes)
If you want to test local edits on the NAS before pushing to GitHub:
```powershell
.\scripts\deploy-nas.ps1 -Mode local
```
This builds `linux/amd64` locally, streams the image via `docker save | ssh docker load`, backs up SQLite, and restarts the container.

---

## 6. Ongoing `dev` → `prd` Workflow & Rollback

1. **Develop locally**: Use `uv run ...` and local `docker compose up -d --build` against `./data/rss_distill.db` and `./config/config.yaml`.
2. **Push to `main`**: GitHub Actions runs the full verification gate and publishes the new image to GHCR.
3. **Deploy**: Run `.\scripts\deploy-nas.ps1`. Migrations run automatically and idempotently on startup, and a timestamped `.bak` copy of `rss_distill.db` is created beforehand.
4. **Verify**:
   - Confirm `docker compose ps` reports `healthy`.
   - Open `http://<nas-ip>:8080/diagnostics` and confirm `git_sha` matches your commit.

### Rollback
To roll back to any previously published commit:
```powershell
.\scripts\deploy-nas.ps1 -Tag <previous-short-sha>
```
*(If the failed release applied a new DB migration, stop the container on the server first and restore the `.bak-*` SQLite file before starting `<previous-short-sha>`.)*

---

## 7. Useful Server Operations

Run inside `$APP_DIR` on the server:
```bash
# Container status & logs
docker compose ps
docker compose logs -f --tail=100

# Trigger an immediate pipeline run
docker compose exec -T rss-distill rss-distill run-once

# Check feed health, recent runs, and token usage
docker compose exec -T rss-distill rss-distill status

# Verify LLM connectivity after changing models in Settings UI
docker compose exec -T rss-distill rss-distill llm-check
```

### Optional: HTTPS via Reverse Proxy
To serve the UI over HTTPS on your LAN (e.g. `https://news.home.arpa`):
1. Change `ports` in `$APP_DIR/compose.yaml` to `"127.0.0.1:8080:8080"`.
2. Point your reverse proxy (Caddy, Nginx, Traefik, or your NAS's built-in reverse proxy) at `http://127.0.0.1:8080`.
