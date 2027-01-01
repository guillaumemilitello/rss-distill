"""Configuration loading and validation for rss_distill."""

import ipaddress
import logging
import os
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from rss_distill.domain import AutoMarkReadMode, MobileAfterMarkRead, ShareButtonAction

logger = logging.getLogger(__name__)

KNOWN_LLM_PROVIDERS = frozenset({"gemini", "fake"})
KNOWN_EXTRACTION_STRATEGIES = frozenset({"rss_content", "trafilatura", "bs4", "rss_summary"})
KNOWN_DEDUPE_STRATEGIES = frozenset({"shingle"})
FeedProcessingMode = Literal["on_demand", "extract", "distill"]


class ConfigModel(BaseModel):
    """Base config model rejecting unknown keys."""

    model_config = ConfigDict(extra="forbid")


class ServerConfig(ConfigModel):
    """HTTP server and database path settings."""

    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    db_path: str = "data/rss_distill.db"


class AuthConfig(ConfigModel):
    """Authentication, session cookie, invite, TOTP, and Passkey settings."""

    session_days: int = Field(default=30, ge=1, le=365)
    session_renewal_threshold_minutes: int = Field(default=60, ge=1, le=1440)
    invite_ttl_hours: int = Field(default=24, ge=1, le=168)
    trust_proxy_headers: bool = True
    trusted_proxies: list[str] = Field(
        default_factory=lambda: ["127.0.0.1", "::1", "172.16.0.0/12"]
    )
    public_origin: str | None = None
    webauthn_rp_id: str | None = None
    webauthn_rp_name: str = "RSS Distill"
    require_mfa: bool = False
    totp_issuer: str = "RSS Distill"
    login_rate_limit_per_minute: int = Field(default=10, ge=1, le=600)
    max_concurrent_password_hashes: int = Field(default=2, ge=1, le=16)

    @field_validator("trusted_proxies")
    @classmethod
    def validate_trusted_proxies(cls, value: list[str]) -> list[str]:
        """Ensure every trusted proxy entry is a valid IP address or CIDR network."""
        cleaned: list[str] = []
        for entry in value:
            text = entry.strip()
            if not text:
                continue
            try:
                ipaddress.ip_network(text, strict=False)
            except ValueError as exc:
                raise ValueError(f"Invalid trusted_proxies entry '{entry}': {exc}") from exc
            cleaned.append(text)
        return cleaned

    @field_validator("public_origin")
    @classmethod
    def validate_public_origin(cls, value: str | None) -> str | None:
        """Ensure public_origin is a bare http(s) origin without path, query, or fragment."""
        if value is None:
            return None
        cleaned = value.strip().rstrip("/")
        if not cleaned:
            return None
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"auth.public_origin must be http(s)://host[:port]: '{value}'")
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment or parsed.params:
            raise ValueError(
                f"auth.public_origin must not contain a path, query, or fragment: '{value}'"
            )
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"

    @field_validator("webauthn_rp_id")
    @classmethod
    def validate_webauthn_rp_id(cls, value: str | None) -> str | None:
        """Ensure webauthn_rp_id is a bare lowercase hostname without scheme, port, or path."""
        if value is None:
            return None
        cleaned = value.strip().lower()
        if not cleaned:
            return None
        if (
            "://" in cleaned
            or "/" in cleaned
            or ":" in cleaned
            or any(c.isspace() for c in cleaned)
        ):
            raise ValueError(
                f"auth.webauthn_rp_id must be a bare hostname (no scheme/port/path): '{value}'"
            )
        return cleaned


class ReaderConfig(ConfigModel):
    """Reader and pipeline batching settings."""

    title: str = "RSS Distill"
    output_language: str = "en"
    refresh_interval_minutes: int = Field(default=360, ge=0)
    bootstrap_items_per_feed: int = Field(default=3, ge=1)
    max_age_hours: int = Field(default=48, ge=1)
    max_articles_per_batch: int = Field(default=25, ge=1)
    max_batches_per_run: int = Field(default=2, ge=1)
    max_chars_per_article: int = Field(default=12000, ge=100)
    min_words: int = Field(default=120, ge=0)
    max_issues_retained: int = Field(default=10, ge=1, le=200)
    on_demand_processing: bool = True
    show_article_preview: bool = False
    auto_mark_read_mode: AutoMarkReadMode = "tldr_and_timer"
    auto_mark_read_delay_seconds: int = Field(default=3, ge=0, le=120)
    mobile_after_mark_read: MobileAfterMarkRead = "back_to_list"
    share_button_action: ShareButtonAction = "share"


class ModelProfileConfig(ConfigModel):
    """Configuration for a named LLM model profile."""

    provider: str
    model: str
    api_key_env: str = "GEMINI_API_KEY"
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_output_tokens: int = Field(default=8192, ge=1)
    timeout_seconds: int = Field(default=60, ge=1)
    thinking_level: Literal["minimal", "low", "medium", "high"] | None = None
    thinking_budget: int | None = Field(default=None, ge=0)

    @field_validator("provider")
    @classmethod
    def validate_provider(cls, value: str) -> str:
        """Ensure provider is registered."""
        if value not in KNOWN_LLM_PROVIDERS:
            known = ", ".join(sorted(KNOWN_LLM_PROVIDERS))
            raise ValueError(f"Unknown LLM provider '{value}'. Known providers: {known}")
        return value


class RoutingConfig(ConfigModel):
    """Ordered profile names per LLM task."""

    triage: list[str] = Field(default_factory=list)
    distill: list[str] = Field(default_factory=list)


class PricingConfig(ConfigModel):
    """Token pricing per million tokens."""

    input: float = Field(default=0.0, ge=0.0)
    output: float = Field(default=0.0, ge=0.0)


class LLMConfig(ConfigModel):
    """LLM orchestration, model profiles, routing, and budget settings."""

    enabled: bool = True
    orchestration: Literal["multi_stage", "single_pass", "passthrough"] = "multi_stage"
    models: dict[str, ModelProfileConfig] = Field(default_factory=dict)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    retry_attempts: int = Field(default=2, ge=1)
    distill_chunk_size: int = Field(default=10, ge=1)
    triage_lead_chars: int = Field(default=200, ge=50)
    prompt_max_chars_per_article: int = Field(default=12000, ge=200)
    triage_system_prompt: str | None = None
    distill_system_prompt: str | None = None
    daily_input_token_budget: int = Field(default=500000, ge=0)
    pricing_per_million: dict[str, PricingConfig] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_routing_profiles(self) -> "LLMConfig":
        """Ensure all routed profile names exist in models."""
        for task_name, route in (
            ("triage", self.routing.triage),
            ("distill", self.routing.distill),
        ):
            for profile_name in route:
                if profile_name not in self.models:
                    raise ValueError(
                        f"Routing '{task_name}' references unknown model profile '{profile_name}'"
                    )
        return self


class ExtractionConfig(ConfigModel):
    """Content extraction strategy order and image fetching settings."""

    strategies: list[str] = Field(
        default_factory=lambda: ["rss_content", "trafilatura", "bs4", "rss_summary"]
    )
    fetch_images: bool = True
    fetch_images_on_feed_fetch: bool = True
    max_images_per_article: int = Field(default=5, ge=1, le=20)
    min_image_dimension: int = Field(default=80, ge=0, le=1000)
    max_image_bytes: int = Field(default=1_048_576, ge=10_240, le=10_485_760)

    @field_validator("strategies")
    @classmethod
    def validate_strategies(cls, value: list[str]) -> list[str]:
        """Ensure all extraction strategies are known."""
        if not value:
            raise ValueError("extraction.strategies must not be empty")
        for strategy in value:
            if strategy not in KNOWN_EXTRACTION_STRATEGIES:
                known = ", ".join(sorted(KNOWN_EXTRACTION_STRATEGIES))
                raise ValueError(
                    f"Unknown extraction strategy '{strategy}'. Known strategies: {known}"
                )
        return value


class DedupeConfig(ConfigModel):
    """Deduplication strategy and thresholds."""

    strategy: str = "shingle"
    title_similarity_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    recent_window_hours: int = Field(default=72, ge=1)

    @field_validator("strategy")
    @classmethod
    def validate_strategy(cls, value: str) -> str:
        """Ensure dedupe strategy is known."""
        if value not in KNOWN_DEDUPE_STRATEGIES:
            known = ", ".join(sorted(KNOWN_DEDUPE_STRATEGIES))
            raise ValueError(f"Unknown dedupe strategy '{value}'. Known strategies: {known}")
        return value


class FiltersConfig(ConfigModel):
    """Global deterministic article blocking filters (keywords and regex)."""

    blocked_keywords: list[str] = Field(default_factory=list)
    blocked_regex: list[str] = Field(default_factory=list)

    @field_validator("blocked_regex")
    @classmethod
    def validate_regexes(cls, value: list[str]) -> list[str]:
        """Ensure all regex patterns compile cleanly."""
        for pattern in value:
            try:
                re.compile(pattern, re.IGNORECASE)
            except re.error as exc:
                raise ValueError(f"Invalid regex '{pattern}': {exc}") from exc
        return value


_UPLOAD_KEY_RE = re.compile(r"^upload:[0-9a-f]{16,64}$")


def validate_icon_spec(value: str | None) -> str | None:
    """Validate an optional feed/group icon override (emoji/glyph, http(s) URL, or upload key)."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if _UPLOAD_KEY_RE.fullmatch(cleaned):
        return cleaned
    parsed = urlparse(cleaned)
    if parsed.scheme or "://" in cleaned:
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Icon URL must be http(s) with a valid host: '{cleaned}'")
        return cleaned
    if len(cleaned) > 16:
        raise ValueError(f"Icon text/emoji override must be at most 16 characters: '{cleaned}'")
    return cleaned


class FeedConfig(ConfigModel):
    """Single RSS/Atom feed subscription."""

    name: str
    url: str
    category: str = "General"
    icon: str | None = None
    full_content_in_rss: bool = False
    refresh_interval_minutes: int | None = Field(default=None, ge=0)
    processing_mode: FeedProcessingMode | None = None
    max_age_hours: int | None = Field(default=None, ge=1)
    bootstrap_items: int | None = Field(default=None, ge=1)
    blocked_keywords: list[str] = Field(default_factory=list)
    blocked_regex: list[str] = Field(default_factory=list)
    distill_provider: str | None = None
    distill_model: str | None = None
    distill_prompt: str | None = None

    @field_validator("blocked_regex")
    @classmethod
    def validate_blocked_regex(cls, value: list[str]) -> list[str]:
        """Ensure all per-feed title blocking regex patterns compile cleanly."""
        for pattern in value:
            try:
                re.compile(pattern, re.IGNORECASE)
            except re.error as exc:
                raise ValueError(f"Invalid feed blocked_regex '{pattern}': {exc}") from exc
        return value

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        """Ensure feed URL uses http or https and has a netloc."""
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Feed URL must be http(s) with a valid host: '{value}'")
        return value

    @field_validator("icon")
    @classmethod
    def validate_feed_icon(cls, value: str | None) -> str | None:
        """Ensure optional per-feed icon override is a valid emoji/glyph, URL, or upload key."""
        return validate_icon_spec(value)

    @field_validator("distill_provider")
    @classmethod
    def validate_distill_provider(cls, value: str | None) -> str | None:
        """Ensure optional per-feed distill_provider is known when set."""
        if value is None or value == "":
            return None
        if value not in KNOWN_LLM_PROVIDERS:
            known = ", ".join(sorted(KNOWN_LLM_PROVIDERS))
            raise ValueError(f"Unknown LLM provider '{value}'. Known providers: {known}")
        return value


class _YamlDictSource(PydanticBaseSettingsSource):
    """Settings source backed by a pre-loaded YAML dict (lower priority than env vars)."""

    def __init__(self, settings_cls: type[BaseSettings], data: dict[str, Any]) -> None:
        super().__init__(settings_cls)
        self._data = data

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return self._data.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self._data)


_PENDING_YAML_DATA: dict[str, Any] = {}


class RetentionConfig(ConfigModel):
    """Bounded retention policies for database rows, text, and config backups."""

    prune_text_after_days: int = Field(default=30, ge=0)
    delete_articles_after_days: int = Field(default=90, ge=0)
    cleanup_interval_hours: int = Field(default=24, ge=0)
    max_runs_retained: int = Field(default=200, ge=10)
    max_config_backups: int = Field(default=20, ge=1, le=200)


class LoggingConfig(ConfigModel):
    """Structured logging, rotation, and in-memory diagnostics ring buffer."""

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    file_path: str | None = "data/logs/rss_distill.log"
    max_bytes: int = Field(default=5_000_000, ge=100_000)
    backup_count: int = Field(default=3, ge=0, le=20)
    ring_buffer_size: int = Field(default=500, ge=50, le=5000)


class ServicesConfig(ConfigModel):
    """Loopback gRPC microservice addresses and timeouts."""

    host: str = "127.0.0.1"
    fetch_port: int = Field(default=50051, ge=1, le=65535)
    extract_port: int = Field(default=50052, ge=1, le=65535)
    distill_port: int = Field(default=50054, ge=1, le=65535)
    rpc_timeout_seconds: int = Field(default=300, ge=5)
    log_dir: str = "logs"

    def address_for(self, stage: str) -> str:
        """Return host:port for a given pipeline stage."""
        ports = {
            "fetch": self.fetch_port,
            "extract": self.extract_port,
            "distill": self.distill_port,
        }
        if stage not in ports:
            raise ValueError(f"Unknown gRPC stage '{stage}'")
        return f"{self.host}:{ports[stage]}"


class ScheduledJobConfig(ConfigModel):
    """Single configurable scheduled job triggering ordered gRPC stages."""

    name: str
    interval_minutes: int = Field(ge=1)
    stages: list[Literal["fetch", "extract", "distill"]]
    accounts: list[str] = Field(default_factory=lambda: ["default"])
    enabled: bool = True

    @field_validator("stages")
    @classmethod
    def validate_stages_non_empty(
        cls, value: list[Literal["fetch", "extract", "distill"]]
    ) -> list[Literal["fetch", "extract", "distill"]]:
        """Ensure a scheduled job has at least one stage."""
        if not value:
            raise ValueError("scheduler.jobs[].stages must not be empty")
        return value


class SchedulerConfig(ConfigModel):
    """Config-driven gRPC job schedule."""

    poll_seconds: int = Field(default=15, ge=1, le=300)
    jobs: list[ScheduledJobConfig] = Field(default_factory=list)


class AppConfig(BaseSettings):
    """Top-level application configuration."""

    model_config = SettingsConfigDict(
        env_prefix="RSS_DISTILL__",
        env_nested_delimiter="__",
        extra="forbid",
    )

    server: ServerConfig = Field(default_factory=ServerConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    reader: ReaderConfig = Field(default_factory=ReaderConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    extraction: ExtractionConfig = Field(default_factory=ExtractionConfig)
    dedupe: DedupeConfig = Field(default_factory=DedupeConfig)
    filters: FiltersConfig = Field(default_factory=FiltersConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    services: ServicesConfig = Field(default_factory=ServicesConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    group_icons: dict[str, str] = Field(default_factory=dict)
    feeds: list[FeedConfig] = Field(default_factory=list)

    @field_validator("group_icons")
    @classmethod
    def validate_group_icons(cls, value: dict[str, str]) -> dict[str, str]:
        """Validate group icon overrides and drop blank entries."""
        cleaned: dict[str, str] = {}
        for raw_cat, raw_icon in value.items():
            cat = raw_cat.strip()
            if not cat:
                raise ValueError("group_icons category key must not be empty")
            icon = validate_icon_spec(raw_icon)
            if icon is not None:
                cleaned[cat] = icon
        return cleaned

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Precedence: explicit init kwargs > RSS_DISTILL__* env vars > YAML file > defaults."""
        return (
            init_settings,
            env_settings,
            _YamlDictSource(settings_cls, _PENDING_YAML_DATA),
            file_secret_settings,
        )

    @field_validator("feeds")
    @classmethod
    def validate_unique_feed_urls(cls, value: list[FeedConfig]) -> list[FeedConfig]:
        """Ensure feed URLs are unique."""
        seen: set[str] = set()
        for feed in value:
            if feed.url in seen:
                raise ValueError(f"Duplicate feed URL: '{feed.url}'")
            seen.add(feed.url)
        return value


def effective_refresh_interval(feed_cfg: FeedConfig, config: AppConfig) -> int:
    """Return effective refresh interval in minutes (0 = manual only)."""
    if feed_cfg.refresh_interval_minutes is not None:
        return feed_cfg.refresh_interval_minutes
    return config.reader.refresh_interval_minutes


def effective_processing_mode(feed_cfg: FeedConfig, config: AppConfig) -> FeedProcessingMode:
    """Return effective processing mode for a feed."""
    if feed_cfg.processing_mode is not None:
        return feed_cfg.processing_mode
    return "on_demand" if config.reader.on_demand_processing else "distill"


def effective_bootstrap_items(feed_cfg: FeedConfig, config: AppConfig) -> int:
    """Return effective bootstrap item count for a feed."""
    if feed_cfg.bootstrap_items is not None:
        return feed_cfg.bootstrap_items
    return config.reader.bootstrap_items_per_feed


def min_active_refresh_interval(config: AppConfig) -> int:
    """Return smallest positive refresh interval across feeds (0 if all manual)."""
    if not config.feeds:
        return config.reader.refresh_interval_minutes
    positive = [
        iv for feed_cfg in config.feeds if (iv := effective_refresh_interval(feed_cfg, config)) > 0
    ]
    return min(positive) if positive else 0


def planned_next_run_at(
    last_checked_at: datetime | None,
    interval_minutes: int,
    now: datetime,
) -> datetime | None:
    """Return planned next UTC run timestamp for a feed, or None if manual."""
    if interval_minutes <= 0:
        return None
    if last_checked_at is None:
        return now
    return last_checked_at + timedelta(minutes=interval_minutes)


def resolve_config_path(path: Path | None = None) -> Path:
    """Resolve config path from explicit arg, RSS_DISTILL_CONFIG env var, or default."""
    if path is not None:
        return path
    env_path = os.environ.get("RSS_DISTILL_CONFIG")
    return Path(env_path) if env_path else Path("config/config.yaml")


def _migrate_legacy_config_keys(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Map retired compress* YAML keys to distill* without mutating input.

    Preserves strict extra='forbid' validation for all truly unknown keys while
    preventing startup crashes on pre-rename config.yaml files and allowing old
    config/history backups to restore cleanly.
    """
    data = dict(raw)
    migrated: list[str] = []

    llm = data.get("llm")
    if isinstance(llm, dict):
        llm_copy = dict(llm)
        for old_k, new_k in (
            ("compress_chunk_size", "distill_chunk_size"),
            ("compress_system_prompt", "distill_system_prompt"),
        ):
            if old_k in llm_copy and new_k not in llm_copy:
                llm_copy[new_k] = llm_copy.pop(old_k)
                migrated.append(f"llm.{old_k} -> llm.{new_k}")
        routing = llm_copy.get("routing")
        if isinstance(routing, dict) and "compress" in routing and "distill" not in routing:
            routing_copy = dict(routing)
            routing_copy["distill"] = routing_copy.pop("compress")
            llm_copy["routing"] = routing_copy
            migrated.append("llm.routing.compress -> llm.routing.distill")
        data["llm"] = llm_copy

    services = data.get("services")
    if (
        isinstance(services, dict)
        and "compress_port" in services
        and "distill_port" not in services
    ):
        services_copy = dict(services)
        services_copy["distill_port"] = services_copy.pop("compress_port")
        data["services"] = services_copy
        migrated.append("services.compress_port -> services.distill_port")

    feeds = data.get("feeds")
    if isinstance(feeds, list):
        new_feeds: list[Any] = []
        for idx, feed in enumerate(feeds):
            if isinstance(feed, dict):
                f_copy = dict(feed)
                for old_k, new_k in (
                    ("compress_provider", "distill_provider"),
                    ("compress_model", "distill_model"),
                    ("compress_prompt", "distill_prompt"),
                ):
                    if old_k in f_copy and new_k not in f_copy:
                        f_copy[new_k] = f_copy.pop(old_k)
                        migrated.append(f"feeds[{idx}].{old_k} -> feeds[{idx}].{new_k}")
                if f_copy.get("processing_mode") == "compress":
                    f_copy["processing_mode"] = "distill"
                    migrated.append(f"feeds[{idx}].processing_mode: compress -> distill")
                new_feeds.append(f_copy)
            else:
                new_feeds.append(feed)
        data["feeds"] = new_feeds

    scheduler = data.get("scheduler")
    if isinstance(scheduler, dict) and isinstance(scheduler.get("jobs"), list):
        sched_copy = dict(scheduler)
        new_jobs: list[Any] = []
        for idx, job in enumerate(scheduler["jobs"]):
            if isinstance(job, dict) and isinstance(job.get("stages"), list):
                j_copy = dict(job)
                if "compress" in j_copy["stages"]:
                    j_copy["stages"] = [
                        "distill" if s == "compress" else s for s in j_copy["stages"]
                    ]
                    migrated.append(f"scheduler.jobs[{idx}].stages: compress -> distill")
                new_jobs.append(j_copy)
            else:
                new_jobs.append(job)
        sched_copy["jobs"] = new_jobs
        data["scheduler"] = sched_copy

    return data, migrated


def load_config(path: Path | None = None) -> AppConfig:
    """Load configuration from YAML file with RSS_DISTILL__* env var overrides."""
    load_dotenv()
    config_path = resolve_config_path(path)
    raw: dict[str, Any] = {}
    if config_path.exists():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if loaded is not None:
            if not isinstance(loaded, dict):
                raise ValueError(f"Config file '{config_path}' must contain a YAML mapping")
            raw, migrated = _migrate_legacy_config_keys(loaded)
            if migrated:
                logger.warning(
                    "Migrated legacy config keys in '%s' (update YAML to silence): %s",
                    config_path,
                    ", ".join(migrated),
                )
    _PENDING_YAML_DATA.clear()
    _PENDING_YAML_DATA.update(raw)
    try:
        return AppConfig()
    finally:
        _PENDING_YAML_DATA.clear()


def is_config_writable(path: Path) -> bool:
    """Return True if config file (or its parent directory if absent) is writable."""
    if path.exists():
        return os.access(path, os.W_OK) and os.access(path.parent, os.W_OK)
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return os.access(parent, os.W_OK)


def ensure_config_file(path: Path | None = None) -> Path:
    """Create a starter config.yaml if missing and parent is writable."""
    config_path = resolve_config_path(path)
    if config_path.exists():
        return config_path
    example_path = Path("config/config.example.yaml")
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        if example_path.exists() and config_path.resolve() != example_path.resolve():
            shutil.copy2(example_path, config_path)
        else:
            dumped = yaml.safe_dump(
                AppConfig().model_dump(mode="json"),
                sort_keys=False,
                allow_unicode=True,
            )
            config_path.write_text(dumped, encoding="utf-8")
    except OSError:
        return config_path
    return config_path


def _atomic_write_text(target: Path, content: str) -> None:
    tmp_path = target.with_name(f".{target.name}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(target)


def save_config(
    config: AppConfig,
    path: Path | None = None,
    *,
    now: datetime | None = None,
) -> Path | None:
    """Validate, atomically write config.yaml, and rotate backups in history/."""
    validated = AppConfig.model_validate(config.model_dump())
    config_path = resolve_config_path(path)
    backup_path: Path | None = None
    if config_path.exists():
        history_dir = config_path.parent / "history"
        history_dir.mkdir(parents=True, exist_ok=True)
        stamp = (now or datetime(1970, 1, 1, tzinfo=UTC)).astimezone(UTC)
        ts = stamp.strftime("%Y%m%dT%H%M%SZ")
        backup_path = history_dir / f"config.{ts}.yaml"
        shutil.copy2(config_path, backup_path)
        all_backups = sorted(history_dir.glob("config.*.yaml"), reverse=True)
        for old_backup in all_backups[validated.retention.max_config_backups :]:
            old_backup.unlink(missing_ok=True)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    dumped = yaml.safe_dump(
        validated.model_dump(mode="json"),
        sort_keys=False,
        allow_unicode=True,
    )
    _atomic_write_text(config_path, dumped)
    return backup_path
