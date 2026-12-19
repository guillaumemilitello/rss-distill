"""Frozen domain models and enums for rss_distill."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ArticleStatus = Literal["pending", "delivered", "ignored"]
ArticleSortOrder = Literal["newest", "oldest"]
ArticlesViewMode = Literal["all", "group", "feed", "saved"]
AutoMarkReadMode = Literal["off", "tldr_ready", "timer", "tldr_and_timer"]
MobileAfterMarkRead = Literal["back_to_list", "next_article"]
ShareButtonAction = Literal["share", "copy"]
IgnoreReason = Literal["bootstrap", "too_old", "blocked", "repeat"]
StoryKind = Literal["new", "followup", "passthrough", "other"]
RunTrigger = Literal["schedule", "startup", "manual", "cli"]
RunStatus = Literal["running", "ok", "partial", "failed"]
LLMTask = Literal["triage", "compress"]
ClusterKind = Literal["new", "followup", "repeat_of_previous"]
StageStatus = Literal["idle", "pending", "running", "done", "warning", "error"]
IconKind = Literal["emoji", "image", "default"]
IconSource = Literal["override", "feed", "default"]


class DomainModel(BaseModel):
    """Base frozen model for all domain objects."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class HttpResponse(DomainModel):
    """Response from an HttpClient GET request."""

    status_code: int
    headers: dict[str, str]
    body: bytes
    final_url: str


class ImageCandidate(DomainModel):
    """Discovered image URL and optional alt text from a feed or HTML document."""

    url: str
    alt: str = ""


class FeedEntry(DomainModel):
    """Parsed entry from an RSS or Atom feed."""

    guid: str
    url: str
    title: str
    summary: str = ""
    content: str = ""
    image_url: str | None = None
    image_urls: list[ImageCandidate] = Field(default_factory=list)
    published_at: datetime | None = None


class ParsedFeed(DomainModel):
    """Parsed feed metadata and entries."""

    title: str
    entries: list[FeedEntry]
    icon_url: str | None = None
    site_url: str | None = None


class Extraction(DomainModel):
    """Extracted article text and the strategy that produced it."""

    text: str
    method: str
    image_url: str | None = None
    image_urls: list[ImageCandidate] = Field(default_factory=list)


class Feed(DomainModel):
    """Persisted feed subscription."""

    id: int
    url: str
    name: str
    category: str
    etag: str | None = None
    last_modified: str | None = None
    bootstrapped: bool = False
    consecutive_failures: int = 0
    last_error: str | None = None
    last_checked_at: datetime | None = None
    icon_key: str | None = None
    icon_checked_at: datetime | None = None
    article_count: int = 0
    read_count: int = 0
    unread_count: int = 0
    extracted_count: int = 0
    unextracted_count: int = 0
    compressed_count: int = 0
    uncompressed_count: int = 0


class NewArticle(DomainModel):
    """Article data before persistence."""

    feed_id: int
    guid: str
    canonical_url: str
    url_hash: str
    uuid: str = ""
    title: str
    summary: str = ""
    rss_content: str = ""
    rss_text: str = ""
    image_url: str | None = None
    published_at: datetime | None = None
    discovered_at: datetime
    read_at: datetime | None = None
    saved_at: datetime | None = None
    status: ArticleStatus = "pending"
    ignore_reason: IgnoreReason | None = None


class Article(DomainModel):
    """Persisted article record."""

    id: int
    feed_id: int
    guid: str
    canonical_url: str
    url_hash: str
    uuid: str = ""
    title: str
    summary: str = ""
    rss_content: str = ""
    rss_text: str = ""
    image_url: str | None = None
    has_image: bool = False
    extracted_text: str | None = None
    extraction_method: str | None = None
    compressed_text: str | None = None
    compressed_at: datetime | None = None
    compression_provider: str | None = None
    compression_model: str | None = None
    compression_input_tokens: int = 0
    compression_output_tokens: int = 0
    published_at: datetime | None = None
    discovered_at: datetime
    read_at: datetime | None = None
    saved_at: datetime | None = None
    status: ArticleStatus = "pending"
    ignore_reason: IgnoreReason | None = None
    attempts: int = 0
    issue_id: int | None = None
    story_id: int | None = None


class ProcessedImage(DomainModel):
    """Normalized image bytes with dimensions and deduplication hashes."""

    content_type: str
    data: bytes
    width: int
    height: int
    content_hash: str
    phash: str


class ArticleImageMeta(DomainModel):
    """Metadata for a persisted article image (without binary blob)."""

    id: int
    article_id: int
    position: int = 0
    source_url: str
    alt_text: str = ""
    width: int | None = None
    height: int | None = None
    content_type: str
    size_bytes: int
    content_hash: str = ""
    phash: str = ""


class ArticleImage(DomainModel):
    """Persisted binary image associated with an article."""

    id: int = 0
    article_id: int
    position: int = 0
    source_url: str
    alt_text: str = ""
    width: int | None = None
    height: int | None = None
    content_type: str
    data: bytes
    size_bytes: int
    content_hash: str = ""
    phash: str = ""


class CachedIcon(DomainModel):
    """Persisted binary icon cached for a feed, URL override, or user upload."""

    icon_key: str
    source_url: str | None = None
    content_type: str
    data: bytes
    size_bytes: int
    updated_at: datetime


class ResolvedIcon(DomainModel):
    """UI-ready icon descriptor for a feed or category group."""

    kind: IconKind = "default"
    value: str | None = None
    source: IconSource = "default"


class ArticleCompressionOutput(DomainModel):
    """Structured output from single-article LLM compression."""

    tldr: str
    key_points: list[str]


class StoryCluster(DomainModel):
    """Stage A triage output for a cluster of related articles."""

    category: str
    primary_article_id: int
    covered_article_ids: list[int]
    kind: ClusterKind


class TriageOutput(DomainModel):
    """Structured output from the triage LLM task."""

    clusters: list[StoryCluster]


class Story(DomainModel):
    """Compressed story card."""

    headline: str
    category: str
    tldr: str
    key_points: list[str]
    primary_article_id: int
    covered_article_ids: list[int]
    kind: ClusterKind


class CompressionOutput(DomainModel):
    """Structured output from the compress LLM task."""

    stories: list[Story]


class DedupeResult(DomainModel):
    """Result of deduplicating candidate articles against each other and recent items."""

    groups: list[list[int]]
    repeat_ids: list[int]


class CompressionContext(DomainModel):
    """Context passed to a Compressor."""

    output_language: str = "en"
    category: str | None = None
    recent_headlines: list[str] = Field(default_factory=list)
    dedupe_groups: list[list[int]] = Field(default_factory=list)


class CompressionResult(DomainModel):
    """Validated result from a Compressor."""

    stories: list[Story]
    uncovered_ids: list[int]
    repeat_ids: list[int]
    deferred_ids: list[int] = Field(default_factory=list)
    models_used: str
    prompt_version: str
    input_tokens: int
    output_tokens: int


class CleanupResult(DomainModel):
    """Summary of a scheduled or manual DB retention cleanup."""

    pruned_article_text: int = 0
    deleted_articles: int = 0
    pruned_runs: int = 0
    pruned_issues: int = 0


class Account(DomainModel):
    """Lightweight account record for per-account scoping and display filtering."""

    id: int
    slug: str
    display_name: str
    created_at: datetime


class Issue(DomainModel):
    """Persisted newsletter issue."""

    id: int
    run_id: int
    created_at: datetime
    opened_at: datetime | None = None
    story_count: int
    provider: str
    model: str
    prompt_version: str
    input_tokens: int
    output_tokens: int
    account_id: int = 1
    request_id: str | None = None


class Run(DomainModel):
    """Persisted pipeline run record."""

    id: int
    trigger: RunTrigger
    started_at: datetime
    finished_at: datetime | None = None
    status: RunStatus
    feeds_ok: int = 0
    feeds_failed: int = 0
    new_articles: int = 0
    llm_input_tokens: int = 0
    error: str | None = None
    account_id: int = 1
    request_id: str | None = None


class LLMRequest[T: BaseModel](DomainModel):
    """Request to an LLMProvider."""

    task: LLMTask
    system: str
    user: str
    output_schema: type[T]
    temperature: float = 0.2
    max_output_tokens: int = 8192


class LLMResponse[T: BaseModel](DomainModel):
    """Validated response from an LLMProvider."""

    output: T
    provider: str
    model: str
    input_tokens: int
    output_tokens: int


class IssueView(DomainModel):
    """View model for rendering a single Issue."""

    issue: Issue
    stories: list[Story]
    articles_by_id: dict[int, Article]
    feeds_by_id: dict[int, Feed] = Field(default_factory=dict)


class ArchiveView(DomainModel):
    """View model for rendering the Issues archive."""

    issues: list[Issue]


class FeedArticleCounts(DomainModel):
    """Article statistics for a single feed (all-time or within a time window)."""

    total: int = 0
    read: int = 0
    unread: int = 0
    extracted: int = 0
    unextracted: int = 0
    compressed: int = 0
    uncompressed: int = 0


class FeedArticleSummary(DomainModel):
    """Feed metadata paired with article counts for the Articles explorer."""

    feed: Feed
    article_count: int = 0
    read_count: int = 0
    unread_count: int = 0
    extracted_count: int = 0
    unextracted_count: int = 0
    compressed_count: int = 0
    uncompressed_count: int = 0
    refresh_interval_minutes: int = 0
    next_run_at: datetime | None = None
    refreshing: bool = False
    processing_mode: Literal["on_demand", "extract", "compress"] = "on_demand"
    icon: ResolvedIcon = Field(default_factory=ResolvedIcon)


class ArticlesView(DomainModel):
    """View model for rendering the Reading or Articles page."""

    articles: list[Article] = Field(default_factory=list)
    feeds_by_id: dict[int, Feed] = Field(default_factory=dict)
    feed_summaries: list[FeedArticleSummary] = Field(default_factory=list)
    feed_icons: dict[int, ResolvedIcon] = Field(default_factory=dict)
    group_icons: dict[str, ResolvedIcon] = Field(default_factory=dict)
    from_ts: datetime | None = None
    to_ts: datetime | None = None
    feed_id: int | None = None
    view_mode: ArticlesViewMode = "all"
    selected_category: str | None = None
    preset: str = "all"
    only_unread: bool = False
    show_read: bool = False
    show_ignored: bool = False
    sort_order: ArticleSortOrder = "oldest"
    read_since: datetime | None = None
    total_unread_count: int = 0
    saved_count: int = 0
    saved_counts_by_feed: dict[int, int] = Field(default_factory=dict)
    show_article_preview: bool = False
    auto_mark_read_mode: AutoMarkReadMode = "tldr_and_timer"
    auto_mark_read_delay_seconds: int = 3
    mobile_after_mark_read: MobileAfterMarkRead = "back_to_list"
    share_button_action: ShareButtonAction = "share"
    config_read_only: bool = False


class StageStat(DomainModel):
    """Status and metrics for a single vertical pipeline stage card."""

    stage: str
    step_number: int
    title: str
    status: StageStatus
    badge_text: str
    headline: str
    metrics: list[tuple[str, str]] = Field(default_factory=list)
    expanded: bool = True
    requires_time_range: bool = False


class ArticleCounts(DomainModel):
    """Counts of persisted articles grouped by status."""

    pending: int = 0
    delivered: int = 0
    ignored: int = 0


class ModelTokenUsage(DomainModel):
    """Aggregated token usage per model string."""

    model: str
    input_tokens: int = 0
    output_tokens: int = 0


class LogEntry(DomainModel):
    """Structured in-memory log record for diagnostics."""

    timestamp: str
    level: str
    logger: str
    message: str


class FailingFeedSummary(DomainModel):
    """Summary of a failing feed for /healthz."""

    name: str
    url: str
    consecutive_failures: int
    last_error: str | None = None


class HeaderStatus(DomainModel):
    """Compact status bar data rendered in the base layout header."""

    last_run: Run | None = None
    next_run_at: datetime | None = None
    run_in_progress: bool = False
    failing_feeds: list[Feed] = Field(default_factory=list)
    active_llm: str = "passthrough"
    unread_count: int = 0
    saved_count: int = 0


class HealthStatus(DomainModel):
    """JSON payload returned by GET /healthz."""

    status: Literal["ok", "degraded"]
    db_ok: bool
    run_in_progress: bool
    last_run: Run | None = None
    next_run_at: datetime | None = None
    failing_feeds: list[FailingFeedSummary] = Field(default_factory=list)
    active_llm: str
    git_sha: str = "dev"


class DiagnosticsView(DomainModel):
    """View model for the /diagnostics debugging page."""

    logs: list[LogEntry] = Field(default_factory=list)
    runs: list[Run] = Field(default_factory=list)
    feeds: list[Feed] = Field(default_factory=list)
    recent_articles: list[Article] = Field(default_factory=list)
    article_counts: ArticleCounts = Field(default_factory=ArticleCounts)
    db_size_bytes: int = 0
    log_file_size_bytes: int = 0
    log_level: str = "INFO"
    active_llm: str = "passthrough"


FieldKind = Literal["text", "number", "float", "select", "textarea", "lines", "checkbox"]


class SettingField(DomainModel):
    """Declarative descriptor for one setting input in the Settings UI."""

    name: str
    config_path: str
    label: str
    kind: FieldKind
    min_value: float | None = None
    max_value: float | None = None
    step: float | None = None
    options: list[str] = Field(default_factory=list)
    option_labels: dict[str, str] = Field(default_factory=dict)
    rows: int = 3
    help_text: str = ""
    required: bool = False
    default_placeholder: str = ""
    sync_paths: list[str] = Field(default_factory=list)


class SettingSection(DomainModel):
    """Declarative descriptor for a Settings tab section."""

    id: str
    title: str
    nav_label: str
    kind: Literal[
        "fields", "feeds", "backups", "appearance", "diagnostics", "security", "users"
    ] = "fields"
    fields: list[SettingField] = Field(default_factory=list)


UserRole = Literal["admin", "user"]


class AuthUser(DomainModel):
    """Authenticated user account stored in SQLite."""

    id: int
    email: str
    display_name: str = ""
    role: UserRole = "user"
    is_active: bool = True
    password_hash: str
    totp_secret_enc: str | None = None
    totp_enabled: bool = False
    last_totp_step: int | None = None
    must_change_password: bool = False
    failed_attempts: int = 0
    locked_until: datetime | None = None
    created_at: datetime
    updated_at: datetime


class AuthSession(DomainModel):
    """Opaque persistent session stored hashed in SQLite."""

    id: int
    user_id: int
    token_hash: str
    remember_me: bool = True
    user_agent: str = ""
    ip_address: str = ""
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime


class AuthMfaChallenge(DomainModel):
    """Short-lived single-use challenge between password and TOTP verification."""

    token_hash: str
    user_id: int
    remember_me: bool = True
    expires_at: datetime
    attempts: int = 0


class AuthRecoveryCode(DomainModel):
    """Hashed one-time TOTP recovery code."""

    id: int
    user_id: int
    code_hash: str
    used_at: datetime | None = None


class AuthInvite(DomainModel):
    """Single-use, time-limited user invitation."""

    id: int
    token_hash: str
    email: str
    role: UserRole = "user"
    created_by_user_id: int | None = None
    created_at: datetime
    expires_at: datetime
    used_at: datetime | None = None


class AuthPasskey(DomainModel):
    """Registered WebAuthn/FIDO2 passkey credential for passwordless MFA login."""

    id: int
    user_id: int
    credential_id: str
    public_key: bytes
    sign_count: int = 0
    transports: list[str] = Field(default_factory=list)
    aaguid: str = ""
    label: str = ""
    created_at: datetime
    last_used_at: datetime | None = None


class AuthWebAuthnChallenge(DomainModel):
    """Short-lived WebAuthn registration or authentication challenge."""

    token_hash: str
    user_id: int | None = None
    purpose: Literal["register", "authenticate"]
    challenge_b64: str
    remember_me: bool = True
    expires_at: datetime


class UserPreferences(DomainModel):
    """Per-user reader display preferences stored in SQLite."""

    user_id: int
    show_article_preview: bool | None = None
    auto_mark_read_mode: AutoMarkReadMode | None = None
    auto_mark_read_delay_seconds: int | None = None
    mobile_after_mark_read: MobileAfterMarkRead | None = None
    share_button_action: ShareButtonAction | None = None
    updated_at: datetime


class VerifiedPasskeyRegistration(DomainModel):
    """Verified WebAuthn registration output returned by PasskeyVerifier."""

    credential_id: str
    public_key: bytes
    sign_count: int
    transports: list[str] = Field(default_factory=list)
    aaguid: str = ""


class VerifiedPasskeyAuthentication(DomainModel):
    """Verified WebAuthn assertion output returned by PasskeyVerifier."""

    credential_id: str
    new_sign_count: int
