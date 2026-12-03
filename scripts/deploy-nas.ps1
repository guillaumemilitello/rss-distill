<#
.SYNOPSIS
    Deploy rss-distill to a remote Docker host / NAS over SSH.

.DESCRIPTION
    Reads connection settings from .env.nas (gitignored; copy from .env.nas.example).

    Modes:
      - ghcr (default): Tells the remote host to pull the CI-built image from GHCR
        (requires `docker login ghcr.io` once on the host) and restart via Docker Compose.
      - local: Builds the linux/amd64 Docker image locally, streams it via
        `docker save | ssh docker load`, and restarts via Docker Compose.

.EXAMPLE
    .\scripts\deploy-nas.ps1
    .\scripts\deploy-nas.ps1 -Tag latest
    .\scripts\deploy-nas.ps1 -Mode local
    .\scripts\deploy-nas.ps1 -Mode local -SkipBuild
#>
[CmdletBinding()]
param(
    [ValidateSet("ghcr", "local")]
    [string]$Mode = "ghcr",
    [string]$Tag,
    [switch]$SkipBuild,
    [switch]$NoBackup
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$EnvFile = Join-Path $RepoRoot ".env.nas"

if (-not (Test-Path $EnvFile)) {
    Write-Error "Missing $EnvFile. Copy .env.nas.example to .env.nas and fill in your host details."
    exit 1
}

# Parse KEY=VALUE lines from .env.nas
$cfg = @{}
foreach ($rawLine in Get-Content $EnvFile) {
    $line = $rawLine.Trim()
    if (-not $line -or $line.StartsWith("#")) { continue }
    $parts = $line -split "=", 2
    if ($parts.Count -ne 2) { continue }
    $key = $parts[0].Trim()
    $val = $parts[1].Trim().Trim('"').Trim("'")
    $cfg[$key] = $val
}

$NasHost = $cfg["NAS_HOST"]
$NasUser = $cfg["NAS_USER"]
$NasPort = if ($cfg["NAS_SSH_PORT"]) { $cfg["NAS_SSH_PORT"] } else { "22" }
$NasDir  = if ($cfg["NAS_DIR"]) { $cfg["NAS_DIR"] } else { "/opt/rss-distill" }
$NasKey  = $cfg["NAS_SSH_KEY"]

if (-not $NasHost -or -not $NasUser -or $NasUser -eq "your-ssh-username") {
    Write-Error "Set NAS_HOST and NAS_USER in $EnvFile before deploying."
    exit 1
}

$sshArgs = @("-p", $NasPort, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10")
if ($NasKey) {
    $resolvedKey = $NasKey -replace "^~", $env:USERPROFILE
    if (-not (Test-Path $resolvedKey)) {
        Write-Error "SSH key not found at: $resolvedKey"
        exit 1
    }
    $sshArgs += @("-i", $resolvedKey)
}
$target = "$NasUser@$NasHost"

Push-Location $RepoRoot
try {
    $sha = (git rev-parse --short HEAD).Trim()
    if (-not $sha) {
        Write-Error "Could not determine git SHA."
        exit 1
    }

    $deployTag = if ($Tag) { $Tag } else { $sha }

    $dirty = git status --porcelain
    if ($dirty) {
        if ($Mode -eq "ghcr") {
            Write-Warning "Working tree has uncommitted changes; 'ghcr' mode deploys only what was pushed to GitHub (use -Mode local to test uncommitted changes)."
        } else {
            Write-Warning "Working tree has uncommitted changes; local image will still be tagged with $deployTag."
        }
    }

    $backupCmd = if ($NoBackup) {
        ""
    } else {
        "if [ -f data/rss_distill.db ]; then cp data/rss_distill.db data/rss_distill.db.bak-`$(date +%Y%m%d-%H%M%S); fi && "
    }

    if ($Mode -eq "local") {
        if (-not $SkipBuild) {
            Write-Host "==> Building rss-distill:$deployTag (linux/amd64)..." -ForegroundColor Cyan
            docker build --platform linux/amd64 --build-arg "GIT_SHA=$deployTag" `
                -t "rss-distill:$deployTag" -t "rss-distill:latest" .
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        } else {
            Write-Host "==> Skipping build; using local rss-distill:$deployTag / latest" -ForegroundColor Yellow
        }

        Write-Host "==> Streaming image to $target via SSH..." -ForegroundColor Cyan
        docker save "rss-distill:$deployTag" "rss-distill:latest" | ssh @sshArgs $target "docker load"
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

        $remoteCmd = "cd '$NasDir' && ${backupCmd}TAG=$deployTag docker compose up -d && docker compose ps"
    }
    else {
        $remoteCmd = "cd '$NasDir' && ${backupCmd}TAG=$deployTag docker compose pull && TAG=$deployTag docker compose up -d && docker compose ps"
    }

    Write-Host "==> Deploying rss-distill ($deployTag) on $target ($NasDir)..." -ForegroundColor Cyan
    ssh @sshArgs $target $remoteCmd
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "==> Deployed rss-distill:$deployTag! Check http://${NasHost}:8080/diagnostics" -ForegroundColor Green
}
finally {
    Pop-Location
}
