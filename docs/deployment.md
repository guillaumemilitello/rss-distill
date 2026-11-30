# Deployment Guide — Local `dev` & Synology NAS `prd`

This guide covers how to run `rss-distill` in production (`prd`) on a Synology NAS on your local network while continuing active development (`dev`) on your workstation without the two environments interfering with each other.

---

## 1. Environment Separation (`dev` vs `prd`)

| Concern | Local `dev` (Workstation) | Synology NAS `prd` |
| :--- | :--- | :--- |
| **Compose file** | Repo root `docker-compose.yml` (builds locally) | `/volume1/docker/rss-distill/compose.yaml` (runs pre-built image) |
| **Image tag** | `rss-distill:dev` | `rss-distill:<git-sha>` (or `ghcr.io/<owner>/rss-distill:<git-sha>`) |
| **Config (`/app/config`)** | `./config` (read-write) | `/volume1/docker/rss-distill/config` (**read-write** for Settings UI) |
| **Database (`/app/data`)** | `./data/rss_distill.db` | `/volume1/docker/rss-distill/data/rss_distill.db` |
| **Logs (`/app/logs`)** | `./logs` | `/volume1/docker/rss-distill/logs` |
| **Secrets (`.env`)** | Local `.env` | `/volume1/docker/rss-distill/.env` (separate `RSS_DISTILL_TOKEN`) |
| **Network binding** | `127.0.0.1:8080:8080` | `8080:8080` (LAN) or `127.0.0.1:8080:8080` behind DSM Reverse Proxy |

**Key rule:** Code and tagged Docker images flow one way (`dev` → `prd`). Config, secrets, and SQLite state stay independent in each environment.

---

## 2. Set Up a Git Remote (Recommended)

Before shipping releases, connect the local repository to a remote (e.g. a private GitHub repository). This gives you clean commit history, `GIT_SHA` traceability in logs/diagnostics, and unlocks GHCR + GitHub Actions later.

1. Verify ignored files are not staged (`.env`, `config/config.yaml`, `data/`, `logs/` should stay untracked):
   ```powershell
   git status
   ```
2. Run the verification gate and commit your current work:
   ```powershell
   uv run ruff format --check .
   uv run ruff check .
   uv run mypy src tests
   uv run lint-imports
   uv run pytest --cov=rss_distill --cov-fail-under=90
   ```
   ```powershell
   git add -A
   git commit -m "Prepare release for Synology deployment"
   ```
3. Create an empty private repository on GitHub (or your Git host), then link and push:
   ```powershell
   git remote add origin https://github.com/<owner>/rss_distill.git
   git push -u origin master
   ```
   *(If you prefer `main` as your default branch, run `git branch -M main` before pushing.)*

---

## 3. One-Time Synology NAS Setup

SSH into your Synology NAS (enable SSH in **Control Panel → Terminal & SNMP** if not already enabled).

### 3.1 Create directories
```bash
mkdir -p /volume1/docker/rss-distill/{config,data,logs}
cd /volume1/docker/rss-distill
```

### 3.2 Create `.env`
Create `/volume1/docker/rss-distill/.env`:
```ini
GEMINI_API_KEY="your-gemini-api-key"
RSS_DISTILL_TOKEN="generate-a-long-random-secret"
```
> **Important:** `Dockerfile` sets `RSS_DISTILL__SERVER__HOST=0.0.0.0`, and the server refuses to start on a non-loopback host unless `RSS_DISTILL_TOKEN` is set. Use a strong random token (for example: `openssl rand -hex 32`).

### 3.3 Provide `config/config.yaml`
Copy your production config into `/volume1/docker/rss-distill/config/config.yaml` (starting from `config/config.example.yaml` or your local `config/config.yaml`).

Because you edit settings from the web UI, `/app/config` is mounted **read-write**. Changes saved in the NAS Settings UI stay on the NAS and will not be overwritten when you upgrade the Docker image.

### 3.4 Create `/volume1/docker/rss-distill/compose.yaml`
```yaml
services:
  rss-distill:
    # Option A (SSH load): rss-distill:${TAG:-latest}
    # Option B (GHCR):     ghcr.io/<owner>/rss-distill:${TAG:-latest}
    image: rss-distill:${TAG:-latest}
    platform: linux/amd64
    container_name: rss-distill
    restart: unless-stopped
    ports:
      # Accessible on your LAN at http://<nas-ip>:8080
      # If you use DSM Reverse Proxy (HTTPS), change to "127.0.0.1:8080:8080"
      - "8080:8080"
    env_file:
      - .env
    volumes:
      - /volume1/docker/rss-distill/config:/app/config
      - /volume1/docker/rss-distill/data:/app/data
      - /volume1/docker/rss-distill/logs:/app/logs
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:8080/healthz"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 15s
```

### 3.5 Fix volume permissions (`appuser`)
The container runs as non-root `appuser` (created with `useradd -r` in `Dockerfile`, typically UID/GID `999`). All three mounted directories (`config`, `data`, `logs`) must be writable by `appuser` so that:
- the Settings UI can save `config.yaml`,
- SQLite can write `rss_distill.db` and its `-wal` / `-shm` files,
- `supervisord` and all services can write logs.

After loading or pulling the image for the first time, check the exact UID/GID and apply ownership on the NAS:
```bash
docker run --rm rss-distill:latest id
# Example output: uid=999(appuser) gid=999(appuser)
sudo chown -R 999:999 /volume1/docker/rss-distill/{config,data,logs}
```

---

## 4. Optional: Migrate Existing Local Data to the NAS

If you want `prd` to inherit your already-fetched feeds, history, and issues from `dev`:

1. **Stop the local container** so SQLite cleanly checkpoints its WAL journal:
   ```powershell
   docker compose down
   ```
2. **Copy `data/` and `config/config.yaml`** to the NAS (via `scp` or SMB share):
   ```powershell
   scp data/rss_distill.db* <nas-user>@<nas-ip>:/volume1/docker/rss-distill/data/
   scp config/config.yaml <nas-user>@<nas-ip>:/volume1/docker/rss-distill/config/
   ```
3. **Re-apply ownership** on the NAS:
   ```bash
   sudo chown -R 999:999 /volume1/docker/rss-distill/{config,data,logs}
   ```

If you prefer a clean start on the NAS, skip this section—the app creates a fresh `rss_distill.db` and runs all migrations automatically on startup.

---

## 5. Shipping Images (`dev` → `prd`)

Choose whichever delivery method fits your workflow. Both use the exact same NAS directory layout and `compose.yaml`.

### Option A — Direct LAN Transfer over SSH (Fastest, no registry required)

From your Windows workstation:
```powershell
$sha = git rev-parse --short HEAD
docker build --platform linux/amd64 --build-arg GIT_SHA=$sha -t "rss-distill:$sha" -t "rss-distill:latest" .
docker save "rss-distill:$sha" "rss-distill:latest" | ssh <nas-user>@<nas-ip> "docker load"
```

Then on the Synology NAS:
```bash
cd /volume1/docker/rss-distill
TAG=<sha> docker compose up -d
docker compose ps
```

### Option B — GitHub Container Registry (GHCR)

Once your GitHub remote is configured:

1. Authenticate Docker to GHCR (using a GitHub PAT with `write:packages` on your PC, and `read:packages` on the NAS):
   ```powershell
   echo $env:GHCR_TOKEN | docker login ghcr.io -u <github-username> --password-stdin
   ```
2. Build and push a tagged `linux/amd64` image from your workstation (or automate this in GitHub Actions on push/tag):
   ```powershell
   $sha = git rev-parse --short HEAD
   docker build --platform linux/amd64 --build-arg GIT_SHA=$sha `
     -t "ghcr.io/<owner>/rss-distill:$sha" `
     -t "ghcr.io/<owner>/rss-distill:latest" .
   docker push "ghcr.io/<owner>/rss-distill:$sha"
   docker push "ghcr.io/<owner>/rss-distill:latest"
   ```
3. On the Synology NAS (make sure `compose.yaml` uses `image: ghcr.io/<owner>/rss-distill:${TAG:-latest}`):
   ```bash
   cd /volume1/docker/rss-distill
   TAG=<sha> docker compose pull
   TAG=<sha> docker compose up -d
   docker compose ps
   ```

---

## 6. Ongoing `dev` → `prd` Workflow

1. **Develop locally** on your workstation:
   - Use `uv run ...` and local `docker compose up -d --build` against `./data/rss_distill.db` and `./config/config.yaml`.
   - Keep the verification gate green before committing.
2. **Back up before schema-changing releases** (whenever a new file is added in `src/rss_distill/adapters/migrations/`):
   ```bash
   # On the NAS
   cp /volume1/docker/rss-distill/data/rss_distill.db \
      /volume1/docker/rss-distill/data/rss_distill.db.bak-$(date +%Y%m%d-%H%M%S)
   ```
3. **Promote to `prd`**:
   - Commit & push to your Git remote.
   - Build & ship the image tagged with the new `GIT_SHA` (Option A or Option B).
   - Restart the NAS container (`TAG=<new-sha> docker compose up -d`). Migrations run automatically and idempotently on startup.
4. **Verify**:
   - Check container health: `docker compose ps` (should report `healthy`).
   - Open `http://<nas-ip>:8080/diagnostics` and confirm the running `git_sha` matches `<new-sha>`.

### Rollback
If a release has a bug:
```bash
cd /volume1/docker/rss-distill
TAG=<previous-sha> docker compose up -d
```
*(If the failed release applied a new DB migration, stop the container first and restore the `.bak` SQLite file before starting `<previous-sha>`.)*

---

## 7. Useful NAS Operations

```bash
cd /volume1/docker/rss-distill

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

### Optional: HTTPS via Synology DSM Reverse Proxy
To access the UI over HTTPS on your LAN (e.g. `https://news.nas.local`):
1. Change `ports` in `/volume1/docker/rss-distill/compose.yaml` to `"127.0.0.1:8080:8080"`.
2. In DSM, go to **Control Panel → Login Portal → Advanced → Reverse Proxy → Create**:
   - Source: `HTTPS`, hostname `news.nas.local` (or your LAN domain), port `443`.
   - Destination: `HTTP`, hostname `localhost`, port `8080`.
