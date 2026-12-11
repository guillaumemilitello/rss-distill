# Contributing — Engineering Standards (Humans & AI Agents)

Read [docs/architecture.md](docs/architecture.md) and [docs/project.md](docs/project.md) before writing code. Those two files are the spec. This file covers *how* the code is written.

---

## 1. Verification Gate
A task is **not done** until all of these pass locally. CI runs the same commands.
```powershell
uv run ruff format --check .
uv run ruff check .
uv run mypy src tests
uv run lint-imports
uv run pytest --cov=rss_distill --cov-fail-under=80
```
Never weaken the gate to make it pass (no lowering the coverage threshold, no blanket `# type: ignore`, no `noqa` without a reason comment, no deleted or skipped tests).

---

## 2. Hard Rules
1. **No network in tests.** `pytest-socket` blocks sockets by default. Live tests live only in `tests/live/`, are marked `@pytest.mark.live`, and are excluded by default.
2. **Respect the dependency rule.** `core/` and `pipeline.py` import only `domain`, `ports`, and the standard library. Only `container.py`, `cli.py`, and `web.py` import `adapters/`. `import-linter` enforces this.
3. **No SDK types cross a port.** Adapters convert to/from `domain.py` models and translate SDK exceptions into port exceptions from `ports.py`.
4. **LLM SDKs live in one adapter file each.** v1 uses `google-genai` (`from google import genai`) in `adapters/llm_gemini.py` only. The deprecated `google-generativeai` is banned. Model ids and providers come from config and are **never hard-coded** outside `config.example.yaml` and tests.
5. **Only `HttpClient` adapters do HTTP.** `feedparser` and `trafilatura` only receive bytes or strings.
6. **Check memory before work.** Never extract or compress an article already in the repository.
7. **Never trust LLM output.** Validate IDs, resolve URLs from the DB, render as escaped text.
8. **No `print`, no bare `except`, no `except Exception: pass`.** Catch narrowly, log with context, and record the error on the feed/article/run.
9. **Time comes from the injected `Clock`.** No `datetime.now()` outside `SystemClock`. Store UTC ISO-8601.
10. **Schema changes need a migration.** Add a new `migrations/NNNN_name.sql` and a test. Never edit an existing migration.
11. **Stay in scope.** No email, auth systems, JS frameworks, or new dependencies (including new LLM SDKs) without a decision entry in [PLAN.md](PLAN.md) §3.
12. **Docs are part of the change.** Update the relevant doc in the same commit. Each fact lives in one doc only.

---

## 3. Code Style
- Python 3.12, `src/` layout, files ≤ ~250 LOC, functions ≤ ~40 LOC.
- `mypy --strict`. Cross-module data uses frozen Pydantic models (`ConfigDict(frozen=True, extra="forbid")`), never `dict[str, Any]`.
- Ports are `typing.Protocol` classes (structural typing, so adapters don't inherit from them). Keep ports **small** (1–5 methods) and named after *what* they do, not *how*.
- Constructor injection only: adapters receive their dependencies and config slices in `__init__`. No globals, no singletons, no service locator outside `container.py`.
- Untyped third-party libraries (`feedparser`, `trafilatura`) are imported in one adapter each, with `ignore_missing_imports` scoped to those packages.
- SQL: parameterized only (`?`), writes inside `with repo.transaction():`.
- Ruff rule sets: `E, F, W, I, UP, B, SIM, RUF, S, T20, PTH, DTZ`.
- Jinja2 `autoescape=True`. `|safe` is forbidden on data from feeds or the LLM.

---

## 4. Testing Standards

### 4.1 Test layers
| Layer | Location | What it covers | Speed |
| :--- | :--- | :--- | :--- |
| Unit | `tests/unit/` | Pure core (`canonical`, `filters`, `dedupe`, compression prompt/validation), each adapter in isolation with stubs (e.g. `GeminiProvider` with a stubbed SDK client), decorators | < 3 s |
| Contract | `tests/contract/` | One suite **per port**. Every implementation, including fakes, must pass it. This guarantees adapters are interchangeable and fakes don't lie. | < 5 s |
| Integration | `tests/integration/` | `container.build_app(config, overrides=...)` with real SQLite (temp file), real Jinja, real core, and fakes only at the network edges (`FakeHttpClient`, `FakeLLMProvider`). FastAPI `TestClient` routes. | < 20 s |
| Live (opt-in) | `tests/live/` | Real providers/models from config (`-m live`), a 10-article golden set, schema + quality heuristics | manual |

### 4.2 Contract test pattern
```python
# tests/contract/test_llm_provider_contract.py
class LLMProviderContract:
    @pytest.fixture
    def provider(self) -> LLMProvider: raise NotImplementedError

    def test_returns_validated_schema_instance(self, provider: LLMProvider) -> None: ...
    def test_reports_token_usage(self, provider: LLMProvider) -> None: ...
    def test_invalid_output_raises_llm_output_error(self, provider: LLMProvider) -> None: ...
    def test_rate_limit_raises_llm_rate_limit_error(self, provider: LLMProvider) -> None: ...

class TestFakeProvider(LLMProviderContract):
    @pytest.fixture
    def provider(self) -> LLMProvider: return FakeLLMProvider.scripted(...)

class TestGeminiProvider(LLMProviderContract):
    @pytest.fixture
    def provider(self) -> LLMProvider: return GeminiProvider(client=StubGenaiClient(...), model="test-model")
```
The same pattern applies to `HttpClient`, `FeedParser`, `ExtractionStrategy`, `Deduplicator`, `Compressor`, `Repository`, `Renderer`, `Scheduler`, and `Clock`.

### 4.3 Guidelines
- Arrange / Act / Assert. One behaviour per test. Descriptive names (`test_second_run_with_same_feed_creates_no_issue`).
- Table-driven tests (`pytest.mark.parametrize`) for canonicalization, filters, and validation.
- **Every bug fix starts with a failing test.**
- Fixtures are trimmed real-world samples: RSS 2.0, Atom, malformed XML, clean article HTML, paywall stub, JS wall, LLM JSON (valid, unknown IDs, duplicate IDs, schema error).
- All test doubles live in `tests/fakes.py` (or `adapters/llm_fake.py` for the fake LLM, which also powers `--provider fake` demos) and are covered by contract tests.
- HTML: assert on parsed structure (`bs4`), not exact strings.

---

## 5. Adding or Replacing an Implementation (recipe)
1. Create `src/rss_distill/adapters/<port>_<impl>.py` implementing the Protocol from `ports.py`.
2. Translate all library exceptions into port exceptions. Return only `domain.py` models.
3. Add a line to the matching registry in `container.py` (lazy import string).
4. If it needs a new dependency: add it as an **optional extra** in `pyproject.toml` and a decision entry in `PLAN.md` §3.
5. Add `class Test<Impl>(<Port>Contract)` in `tests/contract/` plus adapter-specific unit tests.
6. Document the new config value in [docs/project.md §2](docs/project.md).

No change to `core/`, `pipeline.py`, or other adapters should be needed. If it is, the port is wrong: fix the port first, in a separate commit.

---

## 6. Workflow
1. Pick the next milestone in [docs/project.md §5](docs/project.md).
2. Ports/domain models first, then contract tests, then the implementation.
3. Run the gate. Commit with Conventional Commits (`feat(llm): add gemini provider`).
4. One milestone = one PR.

## 7. Setup
```powershell
uv sync --all-extras
uv run pre-commit install
```
