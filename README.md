# rss-distill

> **Read less noise. Understand what matters.**
> A single-user, self-hosted RSS reader. It fetches your feeds on a schedule, remembers everything it has already shown you, and uses Gemini to compress only *new* articles into short HTML **Issues**.

## Features
- **Never the same article twice.** Every article is remembered in SQLite by canonical URL and GUID.
- **No repeated stories either.** Coverage of one event from several outlets is merged into one card, and follow-ups to stories from previous days are labelled "Update" or dropped.
- **Cheap and resilient.** Unchanged feeds are skipped (`ETag` / `304`). There is one AI call per batch, and none when there's nothing new. If the AI fails, articles are retried rather than lost.
- **Works without AI.** Passthrough mode builds cards from RSS summaries when no API key is set.
- **Multi-model orchestration in config.** Define named model profiles (e.g. `fast: gemini-3.8-flash`, `strong: gemini-4-hydrogen`) and route tasks between them: `fast` triages & clusters titles/leads while `strong` writes the final summaries for winning clusters—with automatic fallback/escalation between models. Every pipeline block is a swappable port.
- **Per-feed title blocking regex.** Filter noisy RSS entries by title regex per feed (`feeds[].blocked_regex`) during fetch, keeping `/articles` clean while preserving a Diagnostics audit trail.
- **Articles-first reader UI.** Default `/articles` explorer with date/time filtering, collapsible feeds, lazy-loaded details, on-demand extract/compress, and dark mode at `http://127.0.0.1:8080`.
- **Automated DB retention.** Scheduled two-tier cleanup (`retention.cleanup_interval_hours`, default `24`h) prunes old extracted text/images (`30`d) and deletes unreferenced old article rows (`90`d).

## Quick start
```powershell
uv sync --all-extras
Copy-Item .env.example .env                           # set GEMINI_API_KEY (optional)
Copy-Item config/config.example.yaml config/config.yaml
uv run rss-distill llm-check                            # verify configured models
uv run rss-distill check-feeds
uv run rss-distill serve                                # UI + scheduler
```
Other commands: `run-once`, `status`, `preview`, `prune` (see [docs/project.md §4](docs/project.md)).

Container (Docker or Podman): `docker compose up` (UI bound to `127.0.0.1:8080`, data in `./data`). For rootless Podman on Windows/WSL, pass `--userns=keep-id:uid=999,gid=999` so bind mounts match `appuser` (see [.agents/skills/local-docker-deploy/SKILL.md](.agents/skills/local-docker-deploy/SKILL.md)). For HTTPS reverse-proxy setup (Synology DSM, Let's Encrypt, DDNS, and 2FA/Passkey rollout), see [docs/deployment.md](docs/deployment.md).

## How it works
```mermaid
flowchart LR
    A["Feeds"] --> B["Conditional fetch"]
    B --> C{"Known article?"}
    C -- "yes" --> D["skip"]
    C -- "no" --> E["Extract text"]
    E --> F["Dedupe vs batch & last 72h"]
    F --> G["Gemini (1 call) or passthrough"]
    G --> H[("SQLite: Issue + delivered")]
    H --> I["HTML reader"]
```

## Documentation
| Doc | Content |
| :--- | :--- |
| [docs/project.md](docs/project.md) | Scope, configuration, budget, CLI, milestones |
| [docs/architecture.md](docs/architecture.md) | Modules, pipeline rules, AI contract, data model, UI |
| [docs/deployment.md](docs/deployment.md) | Reverse proxy HTTPS, Synology DSM setup, and 2FA/Passkeys migration |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Coding standards, testing, verification gate |
| [AGENTS.md](AGENTS.md) | Entry point for AI coding agents |
| [PLAN.md](PLAN.md) | Review log & decision record |

## Development
```powershell
uv run ruff check . ; uv run mypy src tests ; uv run pytest --cov=rss_distill
```
