# `rss-distill` — Scope, Configuration & Milestones

## 1. Scope

### In scope (v1)
- One user, one machine (laptop, home server, or small VPS).
- Scheduled + on-demand RSS/Atom fetching, with permanent memory of processed articles.
- AI-compressed **Issues** (HTML newsletter pages) containing only new articles.
- A minimal, zero-JS local web UI to read the latest Issue and the archive.
- **Configurable LLM provider and model** (Gemini in v1), with fallback model and **passthrough mode** (no AI).
- Every pipeline block behind a port (Protocol), with swappable adapters (see [architecture §2](architecture.md#2-ports--adapters)).

### Out of scope (v1)
Email/SMTP · multiple users/auth systems · per-story star tracking · headless browsers or paywall bypass · JS frontends · real-time alerts · non-Gemini LLM adapters (the port is ready, but adding another provider is a later decision; see [PLAN.md](../PLAN.md)).

---

## 2. Configuration

Secrets live in `.env`. Everything else lives in `config/config.yaml`. Any YAML value can be overridden by an env var (`RSS_DISTILL__LLM__PRIMARY__MODEL=...`, using pydantic-settings nested delimiter `__`).

### 2.1 `.env`
```ini
GEMINI_API_KEY=""                    # read by the gemini provider (api_key_env below)
RSS_DISTILL_MASTER_KEY=""            # required: 32-byte base64url key (`rss-distill auth generate-key`)
# RSS_DISTILL_ADMIN_EMAIL=""         # optional: bootstrap admin email on first start
# RSS_DISTILL_ADMIN_PASSWORD=""      # optional: bootstrap admin password on first start
```

### 2.2 `config/config.yaml`
```yaml
server:
  host: "127.0.0.1"
  port: 8080
  db_path: "data/rss_distill.db"

auth:
  session_days: 30                     # 1–365
  session_renewal_threshold_minutes: 60
  invite_ttl_hours: 24                 # 1–168
  trust_proxy_headers: true            # honor X-Forwarded-* only from trusted_proxies
  trusted_proxies: ["127.0.0.1", "::1", "172.16.0.0/12"]
  public_origin: null                  # e.g. "https://rss.example.synology.me" (pin external origin for CSRF & WebAuthn)
  webauthn_rp_id: null                 # optional bare hostname override for Passkeys (defaults to public_origin / Host)
  webauthn_rp_name: "RSS Distill"
  require_mfa: false                   # false allows password login during rollout; set true after users enroll TOTP or Passkey
  totp_issuer: "RSS Distill"
  login_rate_limit_per_minute: 10      # per-IP sliding window on login/MFA endpoints
  max_concurrent_password_hashes: 2    # bounds concurrent Argon2id hashes to protect container RAM

reader:
  title: "RSS Distill"
  output_language: "en"
  refresh_interval_minutes: 30        # 0 = manual only
  bootstrap_items_per_feed: 3
  max_age_hours: 48
  max_articles_per_batch: 25
  max_batches_per_run: 2
  max_chars_per_article: 12000
  min_words: 120
  on_demand_processing: true           # true = scheduled/refresh runs fetch only; extract & compress on demand
  show_article_preview: false          # true = show 2-line preview text on both unread and read rows in article list
  auto_mark_read_mode: "tldr_and_timer"  # "tldr_and_timer" | "tldr_ready" | "timer" | "off"
  auto_mark_read_delay_seconds: 3        # 0–120 seconds delay before auto-marking read
  mobile_after_mark_read: "back_to_list" # "back_to_list" | "next_article"
  share_button_action: "share"           # "share" | "copy" (native Web Share with copy fallback, or always copy URL)

llm:
  enabled: true                        # false → passthrough only
  orchestration: "multi_stage"         # "multi_stage" | "single_pass" | "passthrough"

  # Named model profiles (add as many as you want, across any registered provider)
  models:
    fast:
      provider: "gemini"               # key in container.LLM_PROVIDERS
      model: "gemini-3.8-flash"        # verify exact API id with `rss-distill llm-check`
      api_key_env: "GEMINI_API_KEY"
      temperature: 0.1
      max_output_tokens: 4096
      timeout_seconds: 60
    strong:
      provider: "gemini"
      model: "gemini-4-hydrogen"       # verify exact API id with `rss-distill llm-check`
      api_key_env: "GEMINI_API_KEY"
      temperature: 0.2
      max_output_tokens: 8192
      timeout_seconds: 90

  # Task routing: ordered list of profile names (1st = primary, 2nd+ = automatic fallback/escalation)
  routing:
    triage:   ["fast", "strong"]       # Stage A: fast clusters & filters titles/leads; escalates to strong on schema error
    compress: ["strong", "fast"]       # Stage B (or single_pass): strong writes summaries; falls back to fast if rate-limited

  retry_attempts: 3
  daily_input_token_budget: 500000     # Shared BudgetGuard across all models; 0 = unlimited
  pricing_per_million:                 # optional, for per-model cost breakdown in `rss-distill status`
    "gemini-3.8-flash":  { input: 0.0, output: 0.0 }
    "gemini-4-hydrogen": { input: 0.0, output: 0.0 }

extraction:
  strategies: ["rss_content", "trafilatura", "bs4", "rss_summary"]   # order = priority
  fetch_images: true                   # download & deduplicate up to max_images_per_article images into SQLite
  fetch_images_on_feed_fetch: true     # pre-download 1 lead thumbnail on feed refresh (RSS first, then page og:image/lead img fallback)
  max_images_per_article: 5            # max cached images per article (1-20)
  min_image_dimension: 80              # skip tracking pixels / tiny icons below 80px
  max_image_bytes: 1048576             # 1 MB cap per image

dedupe:
  strategy: "shingle"
  title_similarity_threshold: 0.6
  recent_window_hours: 72

filters:
  blocked_keywords: ["sponsored", "promo code", "daily deals"]
  blocked_regex: []

retention:
  prune_text_after_days: 30            # 0 = off
  delete_articles_after_days: 90       # 0 = keep forever
  cleanup_interval_hours: 24           # 0 = off
  max_runs_retained: 200
  max_config_backups: 20

group_icons: {}                         # optional category -> emoji, http(s) URL, or upload:<hash>

feeds:
  - { name: "Ars Technica",   url: "https://feeds.arstechnica.com/arstechnica/index", category: "Tech", icon: null, refresh_interval_minutes: 30, processing_mode: "on_demand", max_age_hours: 48, bootstrap_items: 5, blocked_keywords: ["sponsored"], blocked_regex: ["^Sponsored:", "\\bDeal\\b"], compress_provider: "gemini", compress_model: "gemini-3.5-flash", compress_prompt: null }
  - { name: "Simon Willison", url: "https://simonwillison.net/atom/everything/",      category: "AI & Dev" }
```

Validation (at startup, fails fast with a readable message):
- Unknown keys are rejected (`extra="forbid"`). Feed URLs must be unique and `http(s)`. Numbers must be within bounds.
- `provider` in each profile, profile names referenced in `routing`, extraction `strategies`, and `dedupe.strategy` must exist in the container registries.
- If `llm.enabled` is true and all profiles in a route lack an API key → warn and run in passthrough mode (no crash).

**Orchestrating or swapping models is a config change only:**
- **Use both models together (`multi_stage`)**: `fast` (`gemini-3.8-flash`) triages/clusters titles & short leads; `strong` (`gemini-4-hydrogen`) summarizes only the winning article per cluster (~60% fewer input tokens sent to the larger model).
- **Use one model with fallback (`single_pass`)**: set `orchestration: "single_pass"` and `routing.compress: ["fast", "strong"]` (or `["strong", "fast"]`).
- **Mix providers (future)**: e.g., `fast` on Gemini Flash and `strong` on Anthropic/OpenAI/Ollama—just point each profile in `llm.models` at the desired `provider`.

---

## 3. SLOs & Budget

| Metric | Target |
| :--- | :--- |
| Same article shown twice | **0** (unique `url_hash` / `(feed_id, guid)`) |
| Run time, 30 feeds, nothing new | < 10 s (mostly `304`s) |
| Run time with a full batch | < 120 s |
| One feed or article failing | Never aborts the run. Visible in the UI. |
| LLM failure (any provider) | No article lost (pending → retry → fallback model → passthrough) |
| Daily LLM spend | Capped by `daily_input_token_budget` |
| Test coverage | ≥ 80 % lines. 100 % on `core/compression` validation and `core/canonical`. |

**Token math (provider-independent):** one full batch ≈ 25 articles × ~1,500 tokens ≈ **40k input + ~3k output tokens**. Runs with nothing new make **no** LLM call. At a 6h interval: ≤ ~160k input tokens/day worst case. `rss-distill status` converts tokens to cost using `pricing_per_million`. No prices are hard-coded, because they change.

---

## 4. CLI
| Command | Purpose |
| :--- | :--- |
| `rss-distill serve` | Web UI + scheduler (single process, 1 worker). |
| `rss-distill run-once` | One pipeline run (cron/debug). Exits non-zero on `failed`. |
| `rss-distill check-feeds` | Fetch and parse every feed. Prints status. Does not write to the DB. |
| `rss-distill llm-check` | **Live**: sends a tiny structured request to the primary and fallback models. Prints model id, latency, and whether structured output works. Use it to validate model ids after a config change. |
| `rss-distill status` | Last runs, feed health, article counts, tokens/cost today. |
| `rss-distill preview --fixtures DIR [--provider fake\|gemini]` | Renders an Issue from fixture articles to an HTML file. Used for prompt/template work. |
| `rss-distill prune [--days 30] [--delete-articles-days 90]` | Prunes old article text/images and optionally deletes unreferenced old article rows. |
| `rss-distill auth <generate-key\|setup\|create-invite\|reset-password\|reset-totp\|revoke-sessions\|list-users>` | Manages master key, admin/user credentials, 2FA TOTP, one-time invite links, and active sessions. |

---

## 5. Milestones

Every milestone ends with the **verification gate** ([CONTRIBUTING §1](../CONTRIBUTING.md#1-verification-gate)) green, plus its acceptance tests. Don't start N+1 before N is green. One milestone = one PR.

### M1 — Skeleton: tooling, domain, ports, container, config
- `pyproject.toml` (uv, ruff, mypy strict, pytest, pytest-cov, pytest-socket, import-linter), `.pre-commit-config.yaml`, GitHub Actions CI, `.env.example`, `config/config.example.yaml`.
- `domain.py`, `ports.py` (**all** Protocols + port exceptions), `config.py`, `container.py` (registries, lazy import, overrides), `adapters/clock.py`.
- `tests/contract/` harness (a base contract class per port) + `tests/fakes.py` with every test double.
- **Acceptance**: the config rejects unknown keys, bad URLs, and unknown provider/strategy names. The container builds with all-fake overrides. A missing optional dependency gives a clear error. The import-linter contract passes (core doesn't import adapters or SDKs). `FixedClock` passes the `Clock` contract.

### M2 — Persistence & memory
- `adapters/repo_sqlite.py` + `migrations/0001_init.sql`, `core/canonical.py`, `core/filters.py`.
- **Acceptance**: the `Repository` contract suite passes on `SqliteRepository` (temp file). Migrations are idempotent. Inserting the same `url_hash` or `(feed, guid)` twice is a no-op. Status transitions and the transaction rollback are tested. Canonicalization table tests have ≥ 15 cases. Bootstrap/age/keyword filter tests pass.

### M3 — Fetching, parsing, extraction
- `adapters/http_httpx.py`, `adapters/feed_feedparser.py`, `adapters/extract.py` (TieredExtractor + 4 strategies).
- **Acceptance**: the `HttpClient` contract passes on `HttpxClient` (via `httpx.MockTransport`) and on `FakeHttpClient`. 304, size cap, scheme rejection, and timeout → `HttpError`. `FeedParser` contract on RSS 2.0, Atom, and malformed fixtures. Each strategy has its own fixture tests. Strategy order comes from config and is tested.

### M4 — Pipeline + passthrough + UI (first usable product)
- `core/dedupe.py`, `PassthroughCompressor`, `pipeline.run_once`, `adapters/render_jinja.py` + templates, `web.py` (`/`, `/issues`, `/issues/{id}`), `cli.py run-once|serve`.
- **Acceptance** (integration through the container with fake HTTP, real SQLite, real Jinja): run 1 creates an Issue. Run 2 on the same fixtures creates **no** Issue. A failing feed doesn't abort the run. `/issues/{id}` renders and sets `opened_at`. `<script>` in a title is escaped. Dedupe groups and repeats are tested.

### M5 — Multi-Model LLM Layer & Orchestration
- `core/compression.py` (`SinglePassCompressor`, `MultiStageCompressor`, prompts, `TriageOutput` & `CompressionOutput` validation, bisect), `adapters/llm_fake.py`, `adapters/llm_decorators.py` (`RetryingProvider`, `FallbackChainProvider`, `BudgetGuardProvider`, `ConfigModelRouter`), `adapters/llm_gemini.py` (`google-genai`, structured output), `rss-distill llm-check`.
- **Acceptance**:
  - The `LLMProvider` contract passes on `FakeLLMProvider` and on `GeminiProvider` with a **stubbed SDK client** (injected; no network). SDK exceptions map to port errors.
  - `ModelRouter` & Decorator unit tests: `triage` routes to `fast` (escalating to `strong` on `LLMOutputError`), `compress` routes to `strong` (falling back to `fast` on rate-limit/unavailable), shared daily token budget refusal.
  - `MultiStageCompressor` unit test: proves Stage A (`triage`) drops `repeat_of_previous` items and groups duplicates so Stage B (`compress`) only receives full text for winning clusters.
  - Compression validation: unknown/duplicate IDs, uncovered articles → "Other headlines", bisect, `attempts ≥ 3` → passthrough.
  - Integration: switching `orchestration: single_pass` ↔ `multi_stage` or `provider: fake` ↔ `gemini` in config requires zero code changes.
  - Opt-in live tests: `tests/live/test_llm_live.py -m live`, parametrized over all configured model profiles.

### M6 — Scheduler, refresh, operations
- `adapters/scheduler.py`, lifespan wiring, startup catch-up, run lock, stale-run recovery, `POST /refresh`, `/healthz`, UI header, `check-feeds`, `status`, `prune`, `preview`, the non-loopback token check.
- **Acceptance**: the `Scheduler` contract passes on `AsyncIntervalScheduler` and `ManualScheduler`. Two concurrent refreshes → exactly one run. Catch-up works with `FixedClock`. A stale run is recovered. A non-loopback bind without a token refuses to start.

### M7 — Packaging
- Multi-stage `Dockerfile` (python 3.12-slim + uv), `docker-compose.yml` (volume `./data`, read-only `./config`, port `127.0.0.1:8080:8080`), and a finished README.
- **Acceptance**: `docker compose up` serves the UI. `docker compose run app rss-distill run-once` succeeds in passthrough mode.

---

## 6. v2 Milestones — Multi-Service Backend (All-in-One Container)

Target: a single `linux/amd64` Docker image running independent 24/7 Python gRPC microservices (`fetch`, `extract`, `compress`, `scheduler`, `web`) under `supervisord`, with external mounts for `/app/config`, `/app/data` (SQLite WAL), and `/app/logs`.

### v2-M1 — Accounts, Request IDs & Multi-Process SQLite Hardening
- Migration `0003_accounts_and_request_id.sql` (`accounts` table seeded with `default`, plus `account_id` and `request_id` on `runs` and `issues`).
- `SqliteRepository` hardened for multi-process access (`busy_timeout=15000`, `BEGIN IMMEDIATE`).
- `Account` domain model + account/request filtering on `Repository` (`SqliteRepository` + `FakeRepository`), covered by contract tests.

### v2-M2 — Python Microservice Template, `.proto` Contracts & Commit-Hash Versioning
- Shared service runner template: `SIGTERM`/`SIGINT` graceful shutdown, per-service rotating JSON logs (`service`, `git_sha`, `request_id`, `account_id`), gRPC metadata interceptor, `grpc.health.v1`, and `GetVersion()`.
- `.proto` contracts and generated stubs for `fetch`, `extract`, and `compress`.
- Console entrypoints in `pyproject.toml` (`rss-distill-fetch`, `rss-distill-extract`, `rss-distill-compress`, `rss-distill-scheduler`, `rss-distill-web`).

### v2-M3 — Config-Driven `scheduler-svc` & All-in-One Docker Image
- Config-driven `scheduler.jobs` in `config.yaml` (e.g. `["fetch"]` every 30m) plus scheduled DB retention cleanup (`retention.cleanup_interval_hours`, default `24`h).
- Multi-stage `linux/amd64` `Dockerfile` (`python:3.12-slim` + `uv` + `supervisord` + `--build-arg GIT_SHA`) and `docker-compose.yml` with `/app/config`, `/app/data`, `/app/logs` mounts.

### v2-M4 — Complete gRPC Split & Web UI Account/Request Filtering
- Wire `compress-svc` and `web-svc` (default `/articles` explorer, account/request filtering, plus service versions/health in diagnostics).
