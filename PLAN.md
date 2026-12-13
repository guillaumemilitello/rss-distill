# `rss-distill` — Review Log & Decision Record

> **This file is the decision record, not the spec.** The specs live in exactly one place each:
>
> | Topic | Single source of truth |
> | :--- | :--- |
> | System design, data model, pipeline rules | [docs/architecture.md](docs/architecture.md) |
> | Scope, config, SLOs, milestones | [docs/project.md](docs/project.md) |
> | Coding standards, tests, verification gate | [CONTRIBUTING.md](CONTRIBUTING.md) |
> | Entry point for AI agents | [AGENTS.md](AGENTS.md) |
>
> If two documents disagree, fix the doc instead of guessing. AI agents get confused by duplicated specs that drift apart, so specs are **not** repeated here.

---

## 1. Product in One Paragraph
A **single-user**, self-hosted app. It fetches RSS feeds on a schedule, **remembers every article it has already processed**, compresses only *new* articles with one structured Gemini call, and publishes the result as an **Issue**: a small HTML newsletter page. You read Issues in a minimal local web UI. An article that appeared in an Issue never appears again.

---

## 2. Review #3: Blind Spots Found & How They Were Fixed

| # | Blind spot in the previous plan | Risk | Fix (now in the specs) |
| :--- | :--- | :--- | :--- |
| 1 | **Docs duplicated each other** (PLAN, architecture, project all re-stated the schema & milestones) and had already drifted (e.g. 7 modules listed, but `cli.py` referenced outside the list; web framework "FastHTML / FastAPI / stdlib" undecided). | AI agents implement whichever version they read last. | One source of truth per topic (table above). Concrete choices made: **FastAPI + uvicorn + Jinja2**, **argparse** CLI, explicit `pipeline.py`. |
| 2 | **Data loss on Gemini failure**: the fallback marked articles as `delivered` even when they were never compressed. | News silently gets downgraded or lost. | Articles stay `pending` when compression fails and get retried next run (max 3 attempts). The batch is **split in half and retried** before falling back to *passthrough* cards. Marking articles `delivered` and creating the Issue happen in **one SQLite transaction**. |
| 3 | **LLM output was trusted**: Gemini could invent IDs, drop articles, or put one article in two stories. | Broken links, articles vanishing silently. | A post-validation step drops unknown IDs, keeps the first story for any duplicated ID (first wins), and puts **every uncovered article** in an *"Other headlines"* section. Nothing disappears silently. |
| 4 | **No backlog / first-run policy**: 30 feeds can produce 500+ articles on the first run, but the cap was 25 per run. Where do the other 475 go? | The `pending` queue grows forever, or old news shows up days later. | **Bootstrap mode**: on a feed's first fetch, only the newest `bootstrap_items_per_feed` (default 3) are queued and the rest are recorded as `ignored`. Each run processes up to `max_batches_per_run`; leftovers past `max_age_hours` expire to `ignored`. |
| 5 | **Cross-run story duplicates**: URL memory stops the *same link* from coming back, but tomorrow a *different outlet* covers yesterday's story under a new URL. | The "read less" promise breaks: the same story shows up again. | Two layers: (a) deterministic title-shingle match against articles delivered in the last 72h, (b) the prompt includes recent Issue headlines, and Gemini flags `is_followup` (shown as a small "Update:" card) or `repeat_of_previous` (marked `ignored`). |
| 6 | **Read-state was duplicated** (`articles.status = read` *and* `digest_stories.is_read`), and per-story "Mark read" buttons were added even though the user asked for a *simple* reading interface. | Two sources of truth, plus extra UI and routes. | **The Issue is the unit of reading.** Articles end at `delivered`. Issues have `opened_at`. Per-story read tracking is **out of scope for v1** (listed under future ideas). |
| 7 | **Wrong cost estimate** (`< $0.005/day`). | A false SLO. | Re-estimated from token math (see [project.md §3](docs/project.md)): about **$0.01–0.03 per run that has new articles**. Runs with nothing new cost $0. Default interval raised to **6h**. |
| 8 | **Hard-coded model name**. By late 2026 `gemini-2.5-flash` may be superseded. | Code breaks when the model is deprecated. | Model name comes from config (`GEMINI_MODEL`). The agent must check current model availability when it starts M4. `prompt_version` + `model` are stored on every Issue. |
| 9 | **Security not considered**: POST routes with no auth, Docker publishing `8080` on the LAN, untrusted feed HTML and LLM text rendered, and prompt injection through article content. | XSS, anyone on the LAN triggering paid refreshes, injected summaries. | Bind `127.0.0.1` by default (Docker maps `127.0.0.1:8080:8080`). Optional `RSS_DISTILL_TOKEN` is required if you bind elsewhere. Jinja **autoescape on**, and LLM output rendered as **plain text only**. Article text goes inside clear delimiters marked as *untrusted data*. Fetching only allows `http/https`, with a 5 MB size cap and timeouts. |
| 10 | **Concurrency**: the scheduler and the "Refresh now" button could start overlapping runs. A refresh takes 30–90s, which is too long for a blocking request. | Duplicate Issues, SQLite lock errors, HTTP timeouts. | A single-flight **run lock** (in-process lock + `runs` row with `status='running'`). `POST /refresh` starts a run in the background and redirects right away. The UI shows "Refresh in progress…". |
| 11 | **Missed schedules**: if the machine sleeps or restarts, runs get skipped. | Stale news, with no sign that anything went wrong. | On startup, run immediately if `now - last_successful_run > interval`. The UI header shows the last run status and any failing feeds. |
| 12 | **Untestable time**: freshness, expiry, and scheduling all depend on `now()`. | Flaky tests. | A `Clock` protocol is injected everywhere, and tests use `FixedClock`. All timestamps are stored as **UTC ISO-8601**. |
| 13 | **No schema migrations**. | Every schema change made by an AI breaks existing DBs. | `PRAGMA user_version` + an ordered list of migration SQL files, applied on startup and covered by tests. |
| 14 | **No prompt-quality feedback loop**: offline tests check the schema but not whether summaries are any good. | Prompt regressions go unnoticed. | `tests/live/` holds opt-in `@pytest.mark.live` tests (skipped by default) on a small golden set, plus `rss-distill preview` to render an Issue from fixtures. |
| 15 | **Product was unusable until the AI step worked**. | Integration risk shows up late. | **Passthrough mode** (no API key → cards built from RSS title + summary) is built *before* Gemini. A thin end-to-end slice is working by Milestone 3. |
| 16 | **Untyped third-party libs vs `mypy --strict`** (`feedparser`, `trafilatura`). | The agent fights the type checker or sprinkles `# type: ignore`. | Wrap them in one adapter module each, with `ignore_missing_imports` scoped to those packages only. |
| 17 | **No CI / pre-commit / agent entry file**. | Rules exist only on paper. | GitHub Actions running the verification gate, a `pre-commit` config, and [AGENTS.md](AGENTS.md) so coding agents load the rules automatically. |
| 18 | **Output language unspecified**. | Mixed-language summaries. | `output_language` in config (default `en`). |

### Review #4: Configurable models & swappable blocks
| # | Gap | Fix |
| :--- | :--- | :--- |
| 19 | The LLM was Gemini-specific (`GEMINI_MODEL` env, `GeminiCompressor`), so changing provider meant changing core code. | `LLMProvider` port + `Compressor` port. The model and provider come from `llm.primary` / `llm.fallback` in config (D10, D11). |
| 20 | Only HTTP and the LLM were abstracted. Extraction, dedupe, storage, rendering, and scheduling were concrete. | Every block is a port with a registry-selected adapter (D9). See the [port catalogue](docs/architecture.md#22-port-catalogue). |
| 21 | Fakes could drift from real behaviour, so tests passed while production broke. | **Contract test suites per port**, run against both real adapters and fakes. |
| 22 | No way to check that a model id from config is valid. | `rss-distill llm-check` (live) + startup validation of registry keys. |
| 23 | No runaway-cost protection when switching to a pricier model. | `BudgetGuardProvider` with `daily_input_token_budget`. Tokens and cost are shown in `status`. |

---

## 3. Key Decisions (ADR-lite)

| ID | Decision | Rationale | Rejected alternatives |
| :--- | :--- | :--- | :--- |
| D1 | Single user, no auth by default; localhost bind | The user asked for single-user simplicity | User tables, OAuth |
| D2 | HTML Issues served by a local web UI; no email | The user wants a simple HTML reading interface | SMTP, static-only files (they can't show live status) |
| D3 | FastAPI + uvicorn (1 worker) + Jinja2, zero JS | AI agents know it well; `TestClient` makes integration tests easy | Flask, stdlib `http.server`, React |
| D4 | Scheduler = asyncio task in the FastAPI lifespan, run work in a thread | One process, no extra dependency | APScheduler, cron (cron still works via `rss-distill run-once`) |
| D5 | SQLite (WAL) is the only state | Zero-ops, single user | Postgres, JSON files |
| D6 | One Gemini call per batch, structured output, IDs not URLs | Cheaper, fewer moving parts, no hallucinated links | Separate cluster and summarize calls |
| D7 | Passthrough mode is a first-class feature | Works with no API key and acts as the AI fallback | Failing hard without AI |
| D8 | No headless browser, no paywall bypass | Simplicity and ethics | Playwright |
| D9 | **Ports & adapters for every pipeline block**, with one composition root (`container.py`) and lazy-import registries | Each implementation can be swapped and tested on its own. Contract tests keep fakes honest. AI agents can change one adapter without touching the core. | Direct calls to libraries from the pipeline. DI frameworks (`dependency-injector`, `punq`), which are overkill. |
| D10 | **Two-level LLM abstraction + Task Router**: `LLMProvider` (raw structured generation) + `ModelRouter` (`for_task("triage" \| "compress")`) under `Compressor` (`MultiStageCompressor` / `SinglePassCompressor`). Retry, fallback chains, and budget guard are decorators. | Changing models, fallback order, or 1-stage vs 2-stage orchestration = config edit. Changing provider = 1 adapter file. | LangChain/LiteLLM: heavy, leaky abstractions, extra dependency surface. A single class tied to one model. |
| D11 | **Multi-model orchestration by default (`multi_stage`)**: `fast` profile (`gemini-3.8-flash`) runs Stage A (`triage`: clusters titles/leads & drops repeats, escalating to `strong` on schema error); `strong` profile (`gemini-4-hydrogen`) runs Stage B (`compress`: summarizes only winning cluster articles, falling back to `fast` if rate-limited). | Uses both models for what they do best: Flash handles high-volume triage cheaply (~3k tokens); Hydrogen writes crisp summaries on ~60% fewer articles. Also supports `single_pass` via config. | Sending all 25 full-text articles directly to the largest model on every run. |
| D12 | v1 ships **only the Gemini adapter** (`google-genai`) + `fake` | Keeps dependencies minimal. Other providers are optional extras added later via the recipe in CONTRIBUTING §5. | Shipping OpenAI/Anthropic adapters now (YAGNI). |
| D13 | **v2 All-in-one `linux/amd64` Docker image** with `supervisord` + external mounts (`/app/config`, `/app/data`, `/app/logs`) | One image to build and maintain; each microservice still runs as an independent 24/7 OS process with its own rotating JSON log and auto-restart. | Maintaining separate Dockerfiles/images per service; Windows `.exe` bundles. |
| D14 | **v2 gRPC microservices (`grpcio` + `.proto`)** over loopback (`127.0.0.1`) with commit-hash (`GIT_SHA`) versioning | Typed contracts, process isolation, independent restarts/logging, and zero-code-change path to split across containers/hosts later. | Raw HTTP/JSON ad-hoc scripts; monolithic single-process execution. |
| D15 | **v2 SQLite (WAL + `busy_timeout=15000` + `BEGIN IMMEDIATE`)** mounted at `/app/data/rss_distill.db` | Zero DB daemon maintenance inside the single container; safe for sequential multi-process stage access; trivial file backups. | Embedding a Postgres daemon inside the Python image; running a second DB container. |
| D16 | **v2 Lightweight `accounts` + `request_id` scoping** in SQL & gRPC metadata | Enables per-account and per-request display filtering and end-to-end log tracing without full password/OAuth complexity yet. | Full user auth/JWT system in v2-M1. |
| D17 | **v2 Config-driven `scheduler-svc`** triggering arbitrary stage chains over gRPC | Lets the user schedule `["fetch", "extract"]` every 30m and `["compress"]` on its own interval via `config.yaml` with zero code changes, plus scheduled DB retention cleanup. | Hard-coded 30-minute fetch/scrape loop. |
| D18 | **Remove ranking (`rank-svc`, `core/ranking.py`, 4-tier rules)** in favor of `/articles`-first explorer | v1 focuses on listing all non-blocked articles cleanly by feed and date without ranking overhead. | Maintaining unused `rank-svc` process and 4-tier scoring weights. |
| D19 | **Per-feed title `blocked_regex` inside `fetch`** + **two-tier scheduled DB retention** | Filtering titles during `fetch_stage` avoids an extra microservice hop while keeping blocked rows auditable in Diagnostics and hidden from `/articles`. Two-tier retention (`prune_text_after_days=30`, `delete_articles_after_days=90`, `cleanup_interval_hours=24`) bounds SQLite growth automatically. | Separate `filter-svc` gRPC service; unbounded DB growth. |
| D20 | **Save / Read Later (`saved_at`)** with pinned super-feed on `/articles` | Bookmarking an article sets `saved_at`, extracts + compresses + caches its image on demand, protects it from retention cleanup (`prune_article_text` and `delete_old_articles`), and surfaces it in a pinned `Saved / Read Later` super-feed independent of date/read filters. | Separate `saved_articles` table duplicating article rows. |
| D21 | **Per-feed settings, scheduling & `/articles` auto-refresh** (remove `/processing` and top status bar) | Moves refresh frequency (`refresh_interval_minutes`, `0` = manual), `processing_mode` (`on_demand`/`extract`/`compress`), `max_age_hours`, `bootstrap_items`, and `blocked_keywords` to per-feed config with global defaults; shows `Last` / planned `Next` / errors / refresh button per feed on `/articles`; triggers async refresh of all feeds on `/articles` load. | Global `/processing` page and top-bar status/LLM strip. |
| D22 | **Multi-user RBAC, Argon2id + AES-256-GCM + TOTP 2FA & 30-day sliding sessions** | Replaces `RSS_DISTILL_TOKEN` with SQLite-backed `admin`/`user` accounts, per-user read/saved state (`user_article_states`), `argon2-cffi` password hashing, `cryptography` (HKDF + AES-256-GCM via strict `RSS_DISTILL_MASTER_KEY`) for TOTP secrets at rest, pure-stdlib RFC 6238 TOTP + `segno` QR codes, 24h one-time invite links, and 30-day sliding opaque cookies. | Static shared token; plaintext TOTP secrets in SQLite; session-only cookies; open registration. |
| D23 | **Internet-exposure hardening & WebAuthn Passkeys (`webauthn` adapter)** | Adds `webauthn>=2.5` isolated behind `PasskeyVerifier` (`adapters/auth_webauthn.py`), opt-in `auth.require_mfa` (`false` by default for zero-lockout migration), per-user `user_preferences`, SQLite `llm_daily_usage`, SSRF egress guard + streaming byte caps in `HttpxClient`, non-spoofable `trusted_proxies` / `public_origin`, fail-closed CSRF + per-request CSP nonces across all routes, async Argon2 concurrency cap + IP rate limiting, and hardened Docker Compose (`read_only`, `cap_drop: ALL`, `no-new-privileges`). | Hand-rolling WebAuthn CBOR/COSE crypto; enforcing mandatory MFA immediately on existing accounts; exposing port 8080 directly without reverse proxy TLS. |

---

## 4. Future Ideas (explicitly out of v1)
- Interest learning from clicks.
- Full-text search across past Issues (SQLite FTS5).
- OPML import/export.
- Email delivery of Issues.
