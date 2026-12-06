---
name: local-docker-deploy
description: >-
  Rebuilds and restarts the local rss-distill Docker Compose container when it is
  already running locally, then verifies container health and service status.
  Use when the user asks to push or deploy local code changes to their running
  local Docker container.
---

# Local Docker Deploy

Rebuild and restart the local `rss-distill` Docker container (`docker-compose.yml`) only if it is currently running locally.

## Steps

### 1. Check whether the local container is running

Check the Docker daemon and running `rss-distill` service:

```powershell
docker compose ps --status running --services
```

- If Docker is unreachable or `rss-distill` is **not** listed as running:
  - Do **not** start the container automatically unless the user asked to start it.
  - Report clearly that the local `rss-distill` container is not running (include `docker compose ps` output if helpful) and stop.

### 2. Review mounted local state

Confirm what will persist across the rebuild:
- `./config` (`/app/config`), `./data` (`/app/data`), and `./logs` (`/app/logs`) are bind-mounted, so database state and local config are preserved.
- `docker-compose.yml` reads `.env` and uses `GIT_SHA` (defaults to `dev`).
- Optionally set `GIT_SHA` to the current short commit (e.g., `git rev-parse --short HEAD`) if you want `/diagnostics` to display it; otherwise the default `dev` tag is fine.

### 3. Rebuild and restart the container

Rebuild the image with the latest local code and recreate the container:

```powershell
docker compose up -d --build
```

### 4. Verify health and runtime status

1. Confirm the container is up and `healthy` (allow up to ~30–45s for the 15s `start_period`):

   ```powershell
   docker compose ps
   docker inspect --format "{{.State.Health.Status}}" rss-distill
   ```

2. Verify the application responds inside the container:

   ```powershell
   docker compose exec -T rss-distill curl -fsS http://127.0.0.1:8080/healthz
   docker compose exec -T rss-distill rss-distill status
   ```

3. If the user also asked to trigger an immediate feed fetch:

   ```powershell
   docker compose exec -T rss-distill rss-distill run-once
   ```

4. If the container fails to start or becomes `unhealthy`, inspect the logs before reporting:

   ```powershell
   docker compose logs --tail=50 rss-distill
   ```
