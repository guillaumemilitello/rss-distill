---
name: local-docker-deploy
description: >-
  Rebuilds and restarts the local rss-distill container (Podman or Docker Compose)
  when it is already running locally, then verifies container health and service
  status. Use when the user asks to push or deploy local code changes to their
  running local container.
---

# Local Container Deploy (Podman / Docker)

Rebuild and restart the local `rss-distill` container only if it is currently running locally. Use **Podman** first (default on this machine), or **Docker Compose** if Docker is running instead.

## Steps

### 1. Check whether the local container is running

Check **Podman** first:

```powershell
podman ps --format "table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}"
```

If Podman is unreachable, check **Docker Compose** as a fallback:

```powershell
docker compose ps --status running --services
```

- If neither runtime has `rss-distill` running (or the Podman VM is stopped):
  - Do **not** start the VM or container automatically unless the user asked to start it.
  - Report clearly that the local `rss-distill` container is not running (mention `podman machine list` if the VM is stopped) and stop.

### 2. Review mounted local state

Confirm what will persist across the rebuild:
- `./config` (`/app/config`), `./data` (`/app/data`), and `./logs` (`/app/logs`) are bind-mounted, so database state and local config are preserved.
- `.env` provides runtime secrets (`GEMINI_API_KEY`, `RSS_DISTILL_MASTER_KEY`).
- Set `GIT_SHA` to the current short commit (`git rev-parse --short HEAD`) so `/diagnostics` displays the deployed version.

### 3. Rebuild and restart the container

#### Podman (rootless on Windows / WSL — primary)

```powershell
$sha = git rev-parse --short HEAD
podman build --platform linux/amd64 --build-arg "GIT_SHA=$sha" -t "rss-distill:$sha" -t "rss-distill:latest" -f Dockerfile .
podman rm -f rss-distill
podman run -d --name rss-distill `
  --userns=keep-id:uid=999,gid=999 `
  --restart unless-stopped `
  --security-opt no-new-privileges:true `
  --cap-drop ALL `
  --read-only `
  --tmpfs /tmp:noexec,nosuid,size=64m `
  --memory 1536m --cpus 2.0 --pids-limit 128 `
  -e PYTHONDONTWRITEBYTECODE=1 `
  -p 127.0.0.1:8080:8080 `
  --env-file .env `
  -v ./config:/app/config `
  -v ./data:/app/data `
  -v ./logs:/app/logs `
  --health-cmd "curl -fsS http://127.0.0.1:8080/healthz" `
  --health-interval 30s --health-timeout 5s --health-retries 3 --health-start-period 15s `
  "localhost/rss-distill:$sha"
```

#### Docker Compose (fallback)

```powershell
$env:GIT_SHA = git rev-parse --short HEAD
docker compose up -d --build
```

### 4. Verify health and runtime status

Allow ~30–45s for the 15s `start_period`, then verify:

#### Podman

```powershell
podman ps --format "table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}"
podman exec rss-distill supervisorctl -c /app/docker/supervisord.conf status
podman exec rss-distill curl -fsS http://127.0.0.1:8080/healthz
podman exec rss-distill rss-distill status
```

Optional immediate feed fetch (only if requested):

```powershell
podman exec rss-distill rss-distill run-once
```

On failure, inspect logs:

```powershell
podman logs --tail 50 rss-distill
```

#### Docker Compose

```powershell
docker compose ps
docker inspect --format "{{.State.Health.Status}}" rss-distill
docker compose exec -T rss-distill curl -fsS http://127.0.0.1:8080/healthz
docker compose exec -T rss-distill rss-distill status
```

Optional immediate feed fetch (only if requested):

```powershell
docker compose exec -T rss-distill rss-distill run-once
```

On failure, inspect logs:

```powershell
docker compose logs --tail=50 rss-distill
```

## Podman Troubleshooting (Windows / WSL)

- **Permission denied on `/app/logs/supervisord.log`**: `--userns=keep-id:uid=999,gid=999` maps the host WSL user (`1000`) to `appuser` (`999`). Existing files migrated from Docker Desktop on NTFS may carry stale WSL `$LXUID=999` extended attributes; rewrite them in place (e.g., `ReadAllBytes` / `WriteAllBytes`) to clear the stale metadata.
- **`knownhosts` base64 error from Windows `podman` CLI**: inspect `C:\Users\Guillaume\.ssh\known_hosts` for a malformed or concatenated line. As a fallback, run commands directly inside the VM via `wsl -d podman-machine-default -u user -- podman ...`.
