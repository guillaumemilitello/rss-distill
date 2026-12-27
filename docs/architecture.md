# `rss-distill` — Architecture (Single Source of Truth)

## 1. Principles
1. **Single user, local first.** No auth by default, binds `127.0.0.1`. No email.
2. **Remember everything once.** Every article gets one row in SQLite, forever. An article is never extracted, compressed, or shown twice.
3. **Deterministic first, AI second.** Seen-filter, expiry, keyword filter, and dedupe all run before any LLM call.
4. **AI is narrow, untrusted, and provider-agnostic.** The core never imports an LLM SDK. The model returns *IDs, not URLs*. All output is validated, and failures lose nothing.
5. **Ports & adapters everywhere.** Every block of the pipeline is a `Protocol` (port) with one or more swappable implementations (adapters). Only the **composition root** (`container.py`) knows concrete classes.
6. **The Issue is the unit of reading.** Each run that finds new articles produces one Issue (an HTML newsletter page).

---

## 2. Ports & Adapters

### 2.1 Overview
```mermaid
flowchart LR
    subgraph Entry["Entry points"]
        CLI["cli.py"]
        WEB["web.py"]
    end
    subgraph Root["Composition root"]
        C["container.py (reads config, builds graph)"]
    end
    subgraph Core["Core (pure, no I/O imports)"]
        P["pipeline.py"]
        CMP["core/compression.py"]
        DD["core/dedupe.py"]
        CAN["core/canonical.py"]
    end
    subgraph Ports["ports.py (Protocols)"]
        direction TB
        PCLK["Clock"]
        PHTTP["HttpClient"]
        PFEED["FeedParser"]
        PEXT["ContentExtractor"]
        PDD["Deduplicator"]
        PLLM["LLMProvider"]
        PCOMP["Compressor"]
        PREPO["Repository"]
        PREN["Renderer"]
        PSCH["Scheduler"]
    end
    subgraph Adapters["adapters/ (one file per impl)"]
        A1["SystemClock"]
        A2["HttpxClient"]
        A3["FeedparserParser"]
        A4["TieredExtractor + strategies"]
        A5["GeminiProvider"]
        A6["SqliteRepository"]
        A7["JinjaRenderer"]
        A8["AsyncIntervalScheduler"]
    end
    CLI --> C
    WEB --> C
    C --> P
    C --> Adapters
    P --> Ports
    CMP --> PLLM
    Adapters -. implements .-> Ports
```

**Dependency rule** (enforced by an import-linter test): `core/` and `pipeline.py` may import only `domain.py`, `ports.py`, and the standard library. `adapters/` may import third-party SDKs. Only `container.py`, `cli.py`, and `web.py` import from `adapters/`.

### 2.2 Port catalogue

| Port | Responsibility (signature sketch) | v1 implementation(s) | Test double | Swap examples |
| :--- | :--- | :--- | :--- | :--- |
| `Clock` | `now() -> datetime` (UTC) | `SystemClock` | `FixedClock` (advanceable) | — |
| `HttpClient` | `get(url, headers) -> HttpResponse` (status, headers, body bytes, final_url). Enforces timeout, size cap, scheme allow-list | `HttpxClient` | `FakeHttpClient` (URL → fixture map) | `aiohttp`, caching proxy |
| `FeedParser` | `parse(body: bytes, base_url) -> ParsedFeed` | `FeedparserParser` | real impl + fixtures | `fastfeedparser` |
| `ContentExtractor` | `extract(entry, http) -> Extraction` (text, method) | `TieredExtractor([...strategies])` | `FakeExtractor` | readability service |
| `ExtractionStrategy` | `try_extract(entry, http) -> Extraction \| None` | `RssContentStrategy`, `TrafilaturaStrategy`, `Bs4Strategy`, `RssSummaryStrategy` | per-strategy fixtures | Jina Reader, newspaper4k |
| `Deduplicator` | `dedupe(candidates, recent) -> DedupeResult` (groups + repeats) | `ShingleDeduplicator` | `NoopDeduplicator` | embeddings-based |
| `LLMProvider` | `generate(req: LLMRequest[T]) -> LLMResponse[T]` (low-level, single model call) | `GeminiProvider` | `FakeLLMProvider` (scripted) | OpenAI, Anthropic, Ollama, another Gemini model |
| `ModelRouter` | `for_task(task: LLMTask) -> LLMProvider` (selects & wraps the provider chain for a task: `triage`, `compress`, `verify`) | `ConfigModelRouter` | `FakeModelRouter` | complexity-based dynamic router |
| `Compressor` | `compress(batch, context) -> CompressionResult` (orchestrates single-pass or multi-model pipeline) | `SinglePassCompressor`, `MultiStageCompressor`, `PassthroughCompressor` | `FakeCompressor` | rule-based summarizer |
| `Repository` | Feeds/articles/issues/runs persistence (focused methods + `transaction()`) | `SqliteRepository` | same impl on a temp DB | Postgres |
| `Renderer` | `render_issue(view) -> str`, `render_archive(view) -> str` | `JinjaRenderer` | `FakeRenderer` (repr) | Markdown, RSS output |
| `Scheduler` | `start(job)`, `stop()`, `next_run_at()` | `AsyncIntervalScheduler` | `ManualScheduler` (`tick()`) | cron-only (no-op) |

Rules for every port:
- Inputs and outputs are **frozen Pydantic models from `domain.py`** (never SDK types, never `dict`).
- Errors are **port-level exceptions** defined in `ports.py` (e.g. `HttpError`, `LLMRateLimitError`). Adapters translate SDK exceptions into these.
- Each port has a **contract test suite** that every implementation, including the fake, must pass (see [CONTRIBUTING §4](../CONTRIBUTING.md#4-testing-standards)).

### 2.3 Composition root & registry (`container.py`)
- `build_app(config) -> AppContainer` is the **only** place where concrete classes are instantiated.
- Selection by config uses a small registry of **lazy import strings**, so optional SDKs are only imported when selected:
  ```python
  LLM_PROVIDERS: dict[str, str] = {
      "gemini": "rss_distill.adapters.llm_gemini:GeminiProvider",
      "fake":   "rss_distill.adapters.llm_fake:FakeLLMProvider",   # demo/dev, deterministic
      # "openai": "rss_distill.adapters.llm_openai:OpenAIProvider",  # future, optional extra
  }
  EXTRACTION_STRATEGIES: dict[str, str] = {
      "rss_content": "...:RssContentStrategy",
      "trafilatura": "...:TrafilaturaStrategy",
      "bs4":         "...:Bs4Strategy",
      "rss_summary": "...:RssSummaryStrategy",
  }
  ```
- If an unknown key is used or an optional dependency is missing, startup fails with a clear message (`Provider 'openai' requires: uv sync --extra openai`).
- Tests build the container with `build_app(config, overrides={"http": FakeHttpClient(...), "clock": FixedClock(...)})`.

**Adding a new implementation = 1 adapter file + 1 registry line + run the port's contract tests.** No core change.

---

## 3. Module Layout
```text
src/rss_distill/
├── config.py              # Pydantic Settings (.env) + YAML loader & validation
├── domain.py              # Frozen models & enums (Article, Feed, Issue, Story, LLMRequest…)
├── ports.py               # All Protocols + port-level exception types
├── container.py           # Composition root + registries
├── pipeline.py            # run_once(): orchestration, run lock, transactions
├── core/
│   ├── canonical.py       # URL canonicalization & hashing (pure)
│   ├── filters.py         # bootstrap, age, keyword filters (pure)
│   ├── dedupe.py          # ShingleDeduplicator (pure)
│   └── compression.py     # prompt building, output validation, bisect; LLMCompressor, PassthroughCompressor
├── adapters/
│   ├── clock.py           # SystemClock
│   ├── http_httpx.py      # HttpxClient
│   ├── feed_feedparser.py # FeedparserParser
│   ├── extract.py         # TieredExtractor + 4 strategies
│   ├── llm_gemini.py      # GeminiProvider (google-genai)
│   ├── llm_fake.py        # FakeLLMProvider (also used by tests & demo)
│   ├── llm_decorators.py  # RetryingProvider, FallbackProvider, BudgetGuardProvider
│   ├── repo_sqlite.py     # SqliteRepository + migrations runner
│   ├── migrations/        # 0001_init.sql, …
│   ├── render_jinja.py    # JinjaRenderer
│   ├── templates/         # base/issue/issues .html.j2
│   └── scheduler.py       # AsyncIntervalScheduler
├── web.py                 # FastAPI routes (thin: call container services)
└── cli.py                 # argparse commands (thin)
```
Files stay under about 250 LOC.

---

## 4. Multi-Model Orchestration Layer (Provider-Agnostic)

Instead of hard-wiring a single model, the LLM layer supports **named model profiles** (`fast`, `strong`, `local`, etc.) and **task-based routing** (`triage`, `compress`, `verify`) controlled entirely via `config.yaml`:

```mermaid
flowchart TD
    PIPE["pipeline.py"] --> COMP["Compressor (port)"]
    COMP --> MS["MultiStageCompressor (2-stage)"]
    COMP --> SP["SinglePassCompressor (1-stage)"]
    COMP --> PT["PassthroughCompressor (0 LLM calls)"]

    MS -- "Task: triage (titles + leads)" --> ROUTER["ModelRouter (port)"]
    MS -- "Task: compress (clustered text)" --> ROUTER
    SP -- "Task: compress (all in one)" --> ROUTER

    ROUTER -- "triage route" --> FAST["Retrying(Fallback(fast -> strong))"]
    ROUTER -- "compress route" --> STRONG["Retrying(Fallback(strong -> fast))"]
    FAST & STRONG --> BUDGET["Shared BudgetGuard (daily token cap)"]
    BUDGET --> G_FLASH["GeminiProvider (e.g. gemini-3.8-flash)"]
    BUDGET --> G_HYDRO["GeminiProvider (e.g. gemini-4-hydrogen)"]
```

### 4.1 Three Orchestration Modes (`llm.orchestration` in config)
All three modes implement the exact same `Compressor` port, so `pipeline.py` doesn't know or care which one is active:

1. **`multi_stage` (Recommended when combining Flash + Hydrogen)**:
   - **Stage A — `triage` task (routed to the `fast` profile, e.g. `gemini-3.8-flash`)**:
     - Receives **only titles, sources, and 200-char leads** of all candidate articles (up to 40 items, ~3k input tokens total) plus recent 72h Issue headlines.
     - Clusters same-event articles (`covered_article_ids` + `primary_article_id`), flags `repeat_of_previous` or `followup`, and scores story importance.
   - **Stage B — `compress` task (routed to the `strong` profile, e.g. `gemini-4-hydrogen`)**:
     - Receives the full extracted text **only for the winning primary article** of each surviving cluster (plus short leads of secondary articles for context).
     - Writes the high-quality `headline`, `tldr`, and `key_points`.
     - **Why this wins**: If 25 articles collapse into 10 stories and 3 repeats, the expensive `strong` model only reads 10 articles instead of 25 (~60% token savings on the pricier model) while producing superior prose.
2. **`single_pass` (Simplest / Lowest Latency)**:
   - Sends the batch in one `compress` task call to the configured route (with automatic fallback to the secondary model if the primary fails or hits rate limits).
3. **`passthrough` (Zero AI)**:
   - Builds Issue cards deterministically from RSS titles and summaries. Used when `llm.enabled: false`, when no API key is set, or when the daily budget is exhausted.

### 4.2 `LLMProvider` & `ModelRouter` contracts
```python
T = TypeVar("T", bound=BaseModel)
LLMTask = Literal["triage", "compress"]

class LLMRequest(BaseModel, Generic[T]):      # domain.py
    task: LLMTask
    system: str
    user: str
    output_schema: type[T]
    temperature: float = 0.2
    max_output_tokens: int = 8192

class LLMResponse(BaseModel, Generic[T]):
    output: T                 # already validated against output_schema
    provider: str             # e.g. "gemini"
    model: str                # actual model id that answered (after any fallback)
    input_tokens: int
    output_tokens: int

class LLMProvider(Protocol):                  # ports.py
    name: str
    def generate(self, req: LLMRequest[T]) -> LLMResponse[T]: ...

class ModelRouter(Protocol):                  # ports.py
    def for_task(self, task: LLMTask) -> LLMProvider: ...
```
- An adapter must return a **validated** instance or raise one of: `LLMAuthError`, `LLMRateLimitError`, `LLMUnavailableError`, `LLMOutputError` (invalid/unparseable JSON), `LLMRequestError`.
- An adapter uses the provider's native structured output if it has one (Gemini: `response_schema`). Otherwise it uses JSON mode + `output_schema.model_validate_json`.
- Adapters **do not retry** (SDK retries disabled). Retry, fallback, and budget enforcement are decorators applied by `ConfigModelRouter`.

### 4.3 Decorators (composable, provider-independent)
| Decorator | Behaviour |
| :--- | :--- |
| `RetryingProvider(inner, attempts=3)` | Exponential backoff on `LLMRateLimitError` / `LLMUnavailableError` only. |
| `FallbackChainProvider([p1, p2, ...])` | Walks an ordered list of model profiles (`["strong", "fast"]`). On any non-auth error (including `LLMOutputError`), falls back to the next profile in the chain. |
| `BudgetGuardProvider(inner, tracker, max_input_tokens_per_day)` | Shares a daily token counter across all models. Refuses calls over the daily budget (raises `LLMBudgetExceeded`), so the pipeline falls back to passthrough. |

### 4.4 Compression schemas & validation (`core/compression.py`)
- **Prompts**: versioned (`PROMPT_VERSION = "v1"`). Articles go inside `<untrusted_articles>` delimiters, which the prompt declares to be data, not instructions.
- **Schemas**:
  ```python
  class StoryCluster(BaseModel):               # Stage A (triage) output
      model_config = ConfigDict(frozen=True, extra="forbid")
      category: str
      primary_article_id: int
      covered_article_ids: list[int]
      kind: Literal["new", "followup", "repeat_of_previous"]

  class TriageOutput(BaseModel):
      model_config = ConfigDict(frozen=True, extra="forbid")
      clusters: list[StoryCluster]

  class Story(BaseModel):                      # Stage B / single-pass output
      model_config = ConfigDict(frozen=True, extra="forbid")
      headline: str
      category: str
      tldr: str
      key_points: list[str]                    # 2–3
      primary_article_id: int
      covered_article_ids: list[int]           # includes primary
      kind: Literal["new", "followup", "repeat_of_previous"]

  class CompressionOutput(BaseModel):
      model_config = ConfigDict(frozen=True, extra="forbid")
      stories: list[Story]
  ```
- **Validation (pure)**: drop unknown IDs. A duplicated ID stays in the first story/cluster only. `repeat_of_previous` → articles `ignored` (`repeat`). Clamp `key_points` to 3 and trim long strings. Uncovered input articles go to **"Other headlines"**. URLs and sources always come from the DB.
- **Failure & escalation handling**:
  - Within each task call, `FallbackChainProvider` automatically fails over across the configured model chain (e.g. if `fast` returns invalid JSON on a tricky batch, `strong` takes over; if `strong` is rate-limited, `fast` takes over).
  - If all models in a route fail with `LLMOutputError` → **bisect** the batch (minimum 5). If it still fails, articles stay `pending` with `attempts += 1`. When `attempts ≥ 3` → passthrough card.
  - Every Issue stores `models_used` (e.g. `"triage:gemini/gemini-3.8-flash,compress:gemini/gemini-4-hydrogen"`), `prompt_version`, and total token counts.

---

## 5. Pipeline (`pipeline.run_once`)

```mermaid
flowchart TD
    START["Trigger: schedule / startup catch-up / POST /refresh / CLI"] --> LOCK{"Acquire run lock?"}
    LOCK -- "Busy" --> BUSY["Return 'already running'"]
    LOCK -- "OK" --> FETCH["1. HttpClient: conditional GET per feed"]
    FETCH --> PARSE["2. FeedParser + canonicalize + hash"]
    PARSE --> SEEN{"Repository: known?"}
    SEEN -- "Yes" --> SKIP["Skip"]
    SEEN -- "No" --> INSERT["3. Insert: pending / ignored (bootstrap, too_old, blocked)"]
    INSERT --> EXTRACT["4. ContentExtractor on pending"]
    EXTRACT --> DEDUPE["5. Deduplicator: batch groups + repeats vs last 72h"]
    DEDUPE --> BATCH["6. Select batch (newest first)"]
    BATCH --> COMP["7. Compressor"]
    COMP --> TX["8. ONE transaction: Issue + stories, articles → delivered"]
    TX --> END["Release lock, finish run row"]
```

| Stage | Rule |
| :--- | :--- |
| Fetch | `If-None-Match` / `If-Modified-Since`. `304` → skip. Timeout 15s, max 5 MB, `http/https` only, ≤ 5 redirects, ≤ 4 concurrent requests, custom User-Agent. Failures are recorded on the feed and never abort the run. |
| Canonicalize | Lowercase host, strip `www.`, drop fragment and tracking params (`utm_*`, `fbclid`, `gclid`, `mc_cid`, `mc_eid`, `ref`), sort the query, drop trailing `/`. `url_hash = sha256`. |
| Seen check | Known if `url_hash` **or** `(feed_id, guid)` exists. |
| Bootstrap | On a feed's first successful fetch, only the newest `bootstrap_items_per_feed` entries become `pending`. The rest are `ignored` (`bootstrap`). |
| Filters | Older than `max_age_hours` → `ignored` (`too_old`). Global `blocked_keywords` / `blocked_regex` and per-feed `feeds[].blocked_regex` (title-only, case-insensitive) → `ignored` (`blocked`). Blocked articles are hidden from `/articles` and feed unread/total counts, while remaining remembered by `is_article_known()` and auditable in `/diagnostics`. Missing date → `discovered_at`. |
| Extract | Strategies run in configured order. The first non-`None` result with ≥ `min_words` wins (`rss_summary` has no minimum). A transient failure keeps the article pending (`attempts += 1`). Text is truncated to `max_chars_per_article`. |
| Dedupe | Word 3-gram Jaccard ≥ 0.6 on normalized titles. Groups within the batch are passed to the compressor as hints. Matches against items delivered in the last 72h → `ignored` (`repeat`). |
| Batching | Newest first, ≤ `max_articles_per_batch`, ≤ `max_batches_per_run`. Leftovers stay pending and expire. |
| Commit | Issue + stories + article updates in one transaction. If nothing is new, no Issue is created. |

---

## 6. Data Model (SQLite, WAL)

```mermaid
erDiagram
    FEEDS ||--o{ ARTICLES : publishes
    ARTICLES ||--o{ ARTICLE_IMAGES : caches
    ISSUES ||--o{ STORIES : contains
    ISSUES ||--o{ ARTICLES : delivers
    STORIES ||--o{ ARTICLES : covers
    RUNS ||--o| ISSUES : produces

    FEEDS {
        int id PK
        string url UK
        string name
        string category
        string etag
        string last_modified
        bool bootstrapped
        int consecutive_failures
        string last_error
        string last_checked_at
        string icon_key
        string icon_checked_at
        int article_count
        int read_count
        int unread_count
        int extracted_count
        int unextracted_count
        int compressed_count
        int uncompressed_count
    }
    ARTICLES {
        int id PK
        int feed_id FK
        string guid
        string canonical_url
        string url_hash UK
        string uuid UK
        string title
        string summary
        string rss_content
        string rss_text
        string image_url
        bool has_image
        string extracted_text
        string extraction_method
        string compressed_text
        string compressed_at
        string compression_provider
        string compression_model
        string published_at
        string discovered_at
        string read_at
        string saved_at
        string status "pending|delivered|ignored"
        string ignore_reason
        int attempts
        int issue_id FK
        int story_id FK
    }
    ARTICLE_IMAGES {
        int id PK
        int article_id FK
        int position
        string source_url
        string alt_text
        int width
        int height
        string content_hash
        string phash
        string content_type
        blob data
        int size_bytes
    }
    ISSUES {
        int id PK
        int run_id FK
        string created_at
        string opened_at
        int story_count
        string provider
        string model
        string prompt_version
        int input_tokens
        int output_tokens
    }
    STORIES {
        int id PK
        int issue_id FK
        int position
        string kind "new|followup|passthrough|other"
        string headline
        string category
        string tldr
        string key_points_json
        int primary_article_id FK
    }
    RUNS {
        int id PK
        string trigger "schedule|startup|manual|cli"
        string started_at
        string finished_at
        string status "running|ok|partial|failed"
        int feeds_ok
        int feeds_failed
        int new_articles
        int llm_input_tokens
        string error
    }
```
- Unique: `articles(url_hash)` and `articles(feed_id, guid)`. Index: `articles(status, discovered_at)`.
- v2 Accounts & Traceability (`0003_accounts_and_request_id.sql`): `accounts(id, slug UK, display_name, created_at)` seeded with `id=1, slug='default'`; `runs` and `issues` carry `account_id` (FK → `accounts.id`, default `1`) and nullable `request_id` (UUID propagated via gRPC metadata `x-request-id` / `x-account-id`) with indexes on `(account_id, request_id)`.
- Pragmas: `journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=15000` (with `BEGIN IMMEDIATE` transactions for multi-process safety inside the all-in-one container).
- Migrations: `PRAGMA user_version` + ordered SQL files.
- Timestamps: UTC ISO-8601 from `Clock`.
- **Retention & Cleanup**: `run_retention_cleanup()` runs on `retention.cleanup_interval_hours` (default `24`h, `0` = off) via `scheduler-svc` (and `web.py` lifespan in single-process mode), as well as at the end of `run_once()` and via `rss-distill prune`. It prunes heavy `extracted_text` and `article_images` blobs older than `prune_text_after_days` (default `30`d), deletes unreferenced `articles` rows older than `delete_articles_after_days` (default `90`d, `0` = keep forever), and trims old `runs`/`issues` beyond `max_runs_retained` / `max_issues_retained`. Saved articles (`saved_at IS NOT NULL`) are excluded from both text/image pruning and row deletion.

---

## 7. Web UI (`web.py`)
| Route | Method | Behaviour |
| :--- | :--- | :--- |
| `/` | GET | Redirects (`303`) to `/articles` (Reading view decommissioned). |
| `/articles` | GET | Mobile-first Articles Explorer with a responsive collapsible sidebar (burger toggle on desktop/mobile), independent resizable desktop split panes (`#articles-pane-resizer`) / full-screen mobile reader sheet (`#article-reader`), bottom-sheet / inline filter drawer + active filter chips, per-feed Last/planned Next run & errors, segmented reader tabs (`TL;DR`, `Full Article`, `RSS`, `Details`), automatic on-demand TL;DR generation on open, configurable auto-mark-as-read, configurable mobile post-mark-read navigation, and a configurable Share / Copy Link action (`share_button_action`). |
| `/api/feeds/refresh` | POST | Triggers an asynchronous forced refresh for all configured feeds and returns initial per-feed status JSON. |
| `/api/feeds/{id}/refresh` | POST | Triggers an asynchronous forced refresh for a single feed and returns its status JSON. |
| `/api/feeds/status` | GET | Returns live per-feed refresh state, `last_checked_at`, planned `next_run_at`, error info, filtered unread/total counts, and per-feed saved counts. |
| `/api/articles` | GET | JSON list of article headers (including plain-text `excerpt` preferring cached TL;DR) for a feed, category group, saved scope (optionally scoped by `feed_id`), or all feeds within `[from_ts, to_ts]` (paginated, supports `only_unread` and `only_saved`). |
| `/api/articles/{id}` | GET | Full JSON article payload (`uuid`, `rss_text`, `extracted_text`, `compressed_text`, `read_at`, `image_url`, `has_image`, etc.). |
| `/api/articles/{id}/read` | POST | Mark a single article as read (`read: true`) or unread (`read: false`) and return updated unread counters. |
| `/api/articles/mark-read` | POST | Bulk-mark unread articles as read (globally or scoped to `feed_id`, `category`, or `[from_ts, to_ts]`). |
| `/api/articles/{id}/extract` | POST | On-demand single-article text extraction and lead image caching. |
| `/api/articles/{id}/compress` | POST | On-demand single-article extraction (if needed), LLM compression (`{tldr, body}` adaptive safe Markdown; supports `?force=1` or `{"force": true}` to regenerate), and parallel lead image caching. |
| `/api/articles/{id}/save` | POST | Save (`saved: true`, extracting + compressing + caching image) or unsave (`saved: false`) an article for Read Later. |
| `/api/articles/{id}/image` | GET | Cached lead image bytes (`image/jpeg`, `png`, `webp`, `gif`, `avif`) stored in SQLite. |
| `/api/articles/{id}/images/{image_id}` | GET | Specific cached image bytes for multi-image article galleries. |
| `/api/icons/{icon_key}` | GET | Cached feed/override/uploaded icon bytes (`64×64` WebP or original raster/ICO) stored in SQLite `cached_icons`. |
| `/settings/groups/icon` | POST | Set, upload, or reset a category group icon override in `group_icons`. |
| `/issues` | GET | Archive: date, story count, unread dot (`opened_at IS NULL`). |
| `/issues/{id}` | GET | Issue page. Sets `opened_at` if it is null. |
| `/refresh` | POST | Starts a background forced run if none is running. Redirects with `303`. |
| `/api/auth/csrf` | GET | Returns the active CSRF token JSON (`Cache-Control: no-store`) and ensures the matching CSRF cookie is set (requires authentication). |
| `/sw.js` | GET | Minimal network-only Service Worker (scope `/`, offline navigation fallback only; zero API caching) enabling Android Chrome standalone WebAPK installation. |
| `/site.webmanifest` | GET | Web App Manifest (`id`, `scope: "/"`, `start_url: "/articles"`, `display: "standalone"`, `any` + `maskable` icons, `Cache-Control: no-cache`). |
| `/healthz` | GET | JSON: last run, failing feeds, active provider/model. |

- **Navigation & Shell**: Unified top-right navigation (`Articles` + unread badge, `Settings`) displaying icon + text labels on tablet/desktop (`>= 768px`) and compact icon-only buttons on mobile (`< 768px`), with automatic `⋮` overflow collapse when horizontal space is tight (no mobile bottom bar). `Saved` lives in the `/articles` sidebar; Theme selection (`System`, `Light`, `Dark`) lives in `Settings → Appearance`; admin-only `Diagnostics` lives in `Settings → Diagnostics` (with `/diagnostics` redirecting there). Run status, planned next run, failing feed errors, and refresh controls live per-feed on `/articles`, while LLM provider/model details live inside each article's **Details** tab.
- **Constraints**: zero JS frameworks (minimal dependency-free vanilla JS only for `/articles` lazy loading & reader shell), embedded CSS via Jinja partials, Light/Dark themes, `66ch` editorial prose. Autoescape on; lazy-loaded DOM uses safe `textContent`. LLM/feed text is never marked `|safe`.
- **Security**:
  - **Authentication & MFA**: SQLite-backed `admin`/`user` accounts, Argon2id password hashes (concurrency-bounded by `auth.max_concurrent_password_hashes`), optional WebAuthn Passkeys (`auth.webauthn_rp_id`, `auth.webauthn_rp_name`) and RFC 6238 TOTP 2FA (AES-256-GCM encrypted at rest via `RSS_DISTILL_MASTER_KEY`), one-time 24h invite links, and 30-day sliding `HttpOnly` session cookies (`Secure` + HSTS when served over HTTPS or trusted `X-Forwarded-Proto`). Setting `auth.require_mfa: false` (default) supports a staged migration path where existing password accounts can sign in and enroll a Passkey or TOTP factor before flipping `auth.require_mfa: true`.
  - **Proxy Trust, CSRF & CSP**: `X-Forwarded-*` headers are honored only when `auth.trust_proxy_headers: true` and the peer IP matches `auth.trusted_proxies` (e.g. loopback / Docker bridge). State-changing requests validate `Origin`/`Referer` against `auth.public_origin` (or the resolved scheme/host), paired with `SameSite=Lax` cookies and strict `Content-Security-Policy` headers (including `worker-src 'self'` and `manifest-src 'self'`). CSRF cookies share the 30-day sliding session lifetime (`auth.session_days`) and are never minted on public static/probe paths (`/sw.js`, `/site.webmanifest`, icon assets, `/healthz`). Authenticated safe responses emit `X-CSRF-Token` for client sync, and CSRF mismatches return `403` with `X-CSRF-Error: 1`. On tab/app resume (`visibilitychange`, `resume`, `pageshow`, `online`), `/articles` cancels hung pre-sleep requests, resyncs session/CSRF, silently reloads the articles list, and refreshes feeds after longer absences (`>= 5m`). Login and MFA endpoints are rate-limited (`auth.login_rate_limit_per_minute`).
  - **SSRF Egress Guard**: `HttpClient` (`HttpxClient`) restricts outbound feed, article, icon, and image fetches to `http`/`https`, validates resolved DNS IPs before connecting, and blocks loopback, private, link-local, multicast, and reserved ranges (including across HTTP redirects).
  - **Authorization & Isolation**: Admin-only routes (`/diagnostics`, global `/settings`, `/settings/users`) enforce `role == "admin"` (`403` otherwise); reading/read-later state is isolated per user via `user_article_states`.
- **Scheduler**: the `Scheduler` port is started in the FastAPI lifespan. On startup, a run happens if the last successful run is older than the interval. Runs execute in a thread behind a lock. A stale `running` row is marked `failed` on startup. uvicorn runs with 1 worker.

---

## 8. Observability
Structured stdout logs (`run_id`, `feed`, `article_id`, `stage`, `provider`, `model`). The `runs` table, `/healthz`, and the UI header expose run state. `rss-distill status` prints recent runs, feed health, article counts, and tokens used today.
