"""Port Protocols and port-level exceptions for rss_distill."""

from collections.abc import Callable, Coroutine
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from rss_distill.config import AppConfig
from rss_distill.domain import (
    Account,
    ArchiveView,
    Article,
    ArticleCounts,
    ArticleImage,
    ArticleImageMeta,
    ArticleSortOrder,
    ArticlesView,
    AuthInvite,
    AuthMfaChallenge,
    AuthPasskey,
    AuthRecoveryCode,
    AuthSession,
    AuthUser,
    AuthWebAuthnChallenge,
    CachedIcon,
    CompressionContext,
    CompressionResult,
    DedupeResult,
    DiagnosticsView,
    Extraction,
    Feed,
    FeedArticleCounts,
    FeedEntry,
    HeaderStatus,
    HttpResponse,
    Issue,
    IssueView,
    LLMRequest,
    LLMResponse,
    LLMTask,
    ModelTokenUsage,
    NewArticle,
    ParsedFeed,
    ProcessedImage,
    ResolvedIcon,
    Run,
    RunStatus,
    RunTrigger,
    SettingSection,
    Story,
    UserPreferences,
    UserRole,
    VerifiedPasskeyAuthentication,
    VerifiedPasskeyRegistration,
)

T = TypeVar("T", bound=BaseModel)


class PortError(Exception):
    """Base exception for all port-level errors."""


class HttpError(PortError):
    """Raised when an HTTP request fails, times out, or violates policy."""


class FeedParseError(PortError):
    """Raised when a feed payload cannot be parsed."""


class ExtractionError(PortError):
    """Raised when content extraction fails unexpectedly."""


class RepositoryError(PortError):
    """Raised when a persistence operation fails."""


class LLMError(PortError):
    """Base exception for LLM provider errors."""


class LLMAuthError(LLMError):
    """Raised on authentication/authorization failure."""


class LLMRateLimitError(LLMError):
    """Raised when the provider rate-limits requests."""


class LLMUnavailableError(LLMError):
    """Raised when the provider is temporarily unavailable."""


class LLMOutputError(LLMError):
    """Raised when the LLM returns invalid or unparseable structured output."""


class LLMRequestError(LLMError):
    """Raised when the LLM request itself is invalid."""


class LLMBudgetExceeded(LLMError):
    """Raised when the daily input token budget is exhausted."""


class PasskeyError(PortError):
    """Raised when WebAuthn passkey registration or verification fails."""


class Clock(Protocol):
    """Provides the current UTC time."""

    def now(self) -> datetime: ...


class HttpClient(Protocol):
    """Fetches URLs with timeout, size cap, and scheme enforcement."""

    def get(self, url: str, headers: dict[str, str] | None = None) -> HttpResponse: ...


class FeedParser(Protocol):
    """Parses raw RSS/Atom bytes into a ParsedFeed."""

    def parse(self, body: bytes, base_url: str) -> ParsedFeed: ...


class ExtractionStrategy(Protocol):
    """Single strategy for extracting article text."""

    name: str

    def try_extract(self, entry: FeedEntry, http: HttpClient) -> Extraction | None: ...


class ContentExtractor(Protocol):
    """Extracts article text using configured strategies."""

    def extract(self, entry: FeedEntry, http: HttpClient) -> Extraction: ...


class Deduplicator(Protocol):
    """Deduplicates candidate articles against each other and recent items."""

    def dedupe(self, candidates: list[Article], recent: list[Article]) -> DedupeResult: ...


class LLMProvider(Protocol):
    """Low-level single-model LLM provider."""

    name: str

    def generate(self, req: LLMRequest[T]) -> LLMResponse[T]: ...


class ModelRouter(Protocol):
    """Selects and wraps the provider chain for a given LLMTask."""

    def for_task(self, task: LLMTask) -> LLMProvider: ...


class Compressor(Protocol):
    """Compresses a batch of articles into Story cards."""

    def compress(self, batch: list[Article], context: CompressionContext) -> CompressionResult: ...


class Repository(Protocol):
    """Persistence port for feeds, articles, issues, and runs."""

    def transaction(self) -> AbstractContextManager[None]: ...

    def upsert_account(self, slug: str, display_name: str, created_at: datetime) -> Account: ...

    def get_account(self, slug: str) -> Account | None: ...

    def list_accounts(self) -> list[Account]: ...

    def upsert_feed(self, url: str, name: str, category: str) -> Feed: ...

    def list_feeds(self) -> list[Feed]: ...

    def update_feed_fetch(
        self,
        feed_id: int,
        *,
        etag: str | None,
        last_modified: str | None,
        bootstrapped: bool,
        consecutive_failures: int,
        last_error: str | None,
        last_checked_at: datetime,
    ) -> None: ...

    def is_article_known(self, feed_id: int, guid: str, url_hash: str) -> bool: ...

    def insert_articles(self, articles: list[NewArticle]) -> list[Article]: ...

    def get_article(self, article_id: int, *, user_id: int | None = None) -> Article | None: ...

    def list_pending_articles(self, limit: int) -> list[Article]: ...

    def list_articles_in_range(
        self,
        *,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
        feed_id: int | None = None,
        feed_ids: list[int] | None = None,
        only_unextracted: bool = False,
        only_uncompressed: bool = False,
        only_unread: bool = False,
        only_saved: bool = False,
        read_since: datetime | None = None,
        include_ignored: bool = True,
        sort_order: ArticleSortOrder = "oldest",
        limit: int = 200,
        offset: int = 0,
        user_id: int | None = None,
    ) -> list[Article]: ...

    def count_articles_by_feed(
        self,
        *,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
        only_unread: bool = False,
        read_since: datetime | None = None,
        include_ignored: bool = True,
        user_id: int | None = None,
    ) -> dict[int, FeedArticleCounts]: ...

    def count_unread_articles(self, *, user_id: int | None = None) -> int: ...

    def count_saved_articles(self, *, user_id: int | None = None) -> int: ...

    def count_saved_articles_by_feed(self, *, user_id: int | None = None) -> dict[int, int]: ...

    def set_article_read(
        self, article_id: int, read_at: datetime | None, *, user_id: int | None = None
    ) -> Article | None: ...

    def set_article_saved(
        self, article_id: int, saved_at: datetime | None, *, user_id: int | None = None
    ) -> Article | None: ...

    def mark_articles_read(
        self,
        read_at: datetime,
        *,
        feed_id: int | None = None,
        feed_ids: list[int] | None = None,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
        user_id: int | None = None,
    ) -> int: ...

    def list_recent_delivered_articles(self, since: datetime) -> list[Article]: ...

    def update_article_extraction(
        self,
        article_id: int,
        *,
        extracted_text: str | None,
        extraction_method: str | None,
        attempts: int,
        image_url: str | None = None,
    ) -> None: ...

    def save_article_image(
        self,
        article_id: int,
        *,
        source_url: str,
        content_type: str,
        data: bytes,
        position: int = 0,
        alt_text: str = "",
        width: int | None = None,
        height: int | None = None,
        content_hash: str = "",
        phash: str = "",
    ) -> int: ...

    def get_article_image(self, article_id: int) -> ArticleImage | None: ...

    def get_article_image_by_id(self, article_id: int, image_id: int) -> ArticleImage | None: ...

    def list_article_images_meta(self, article_id: int) -> list[ArticleImageMeta]: ...

    def count_article_images_bulk(self, article_ids: list[int]) -> dict[int, int]: ...

    def update_feed_icon(
        self,
        feed_id: int,
        *,
        icon_key: str | None,
        checked_at: datetime,
    ) -> None: ...

    def save_cached_icon(
        self,
        icon_key: str,
        *,
        source_url: str | None,
        content_type: str,
        data: bytes,
        updated_at: datetime,
    ) -> None: ...

    def get_cached_icon(self, icon_key: str) -> CachedIcon | None: ...

    def list_cached_icon_keys(self) -> set[str]: ...

    def update_article_compression(
        self,
        article_id: int,
        *,
        compressed_text: str,
        compressed_at: datetime,
        provider: str,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None: ...

    def mark_articles_ignored(self, article_ids: list[int], reason: str) -> None: ...

    def increment_article_attempts(self, article_ids: list[int]) -> None: ...

    def create_run(
        self,
        trigger: RunTrigger,
        started_at: datetime,
        *,
        account_id: int = 1,
        request_id: str | None = None,
    ) -> Run: ...

    def finish_run(
        self,
        run_id: int,
        *,
        finished_at: datetime,
        status: RunStatus,
        feeds_ok: int,
        feeds_failed: int,
        new_articles: int,
        llm_input_tokens: int,
        error: str | None,
    ) -> None: ...

    def list_runs(
        self,
        limit: int = 10,
        *,
        account_id: int | None = None,
        request_id: str | None = None,
    ) -> list[Run]: ...

    def get_last_successful_run(self) -> Run | None: ...

    def recover_stale_runs(self, now: datetime) -> int: ...

    def prune_old_runs(self, keep_latest: int) -> int: ...

    def list_recent_articles(self, limit: int = 50) -> list[Article]: ...

    def count_articles_by_status(self) -> ArticleCounts: ...

    def get_token_usage_since(self, since: datetime) -> list[ModelTokenUsage]: ...

    def prune_article_text(self, older_than: datetime) -> int: ...

    def delete_old_articles(self, older_than: datetime) -> int: ...

    def create_issue(
        self,
        *,
        run_id: int,
        created_at: datetime,
        stories: list[Story],
        provider: str,
        model: str,
        prompt_version: str,
        input_tokens: int,
        output_tokens: int,
        account_id: int = 1,
        request_id: str | None = None,
    ) -> Issue: ...

    def get_issue(self, issue_id: int) -> IssueView | None: ...

    def list_issues(
        self,
        *,
        account_id: int | None = None,
        request_id: str | None = None,
    ) -> list[Issue]: ...

    def mark_issue_opened(self, issue_id: int, opened_at: datetime) -> None: ...

    def prune_old_issues(self, keep_latest: int) -> int: ...

    def get_auth_user_by_email(self, email: str) -> AuthUser | None: ...

    def get_auth_user_by_id(self, user_id: int) -> AuthUser | None: ...

    def get_primary_auth_user(self) -> AuthUser | None: ...

    def list_auth_users(self) -> list[AuthUser]: ...

    def create_auth_user(
        self,
        *,
        email: str,
        password_hash: str,
        role: UserRole,
        created_at: datetime,
        display_name: str = "",
        must_change_password: bool = False,
    ) -> AuthUser: ...

    def update_auth_user_credentials(
        self,
        user_id: int,
        *,
        email: str | None = None,
        display_name: str | None = None,
        password_hash: str | None = None,
        must_change_password: bool | None = None,
        updated_at: datetime,
    ) -> AuthUser: ...

    def update_auth_user_admin_fields(
        self,
        user_id: int,
        *,
        role: UserRole | None = None,
        is_active: bool | None = None,
        updated_at: datetime,
    ) -> AuthUser: ...

    def update_auth_user_totp(
        self,
        user_id: int,
        *,
        totp_secret_enc: str | None,
        totp_enabled: bool,
        last_totp_step: int | None = None,
        updated_at: datetime,
    ) -> AuthUser: ...

    def record_auth_failure(
        self,
        user_id: int,
        *,
        failed_attempts: int,
        locked_until: datetime | None,
        updated_at: datetime,
    ) -> None: ...

    def reset_auth_failures(self, user_id: int, updated_at: datetime) -> None: ...

    def record_totp_step(self, user_id: int, step: int, updated_at: datetime) -> None: ...

    def create_session(
        self,
        *,
        user_id: int,
        token_hash: str,
        remember_me: bool,
        user_agent: str,
        ip_address: str,
        created_at: datetime,
        expires_at: datetime,
    ) -> AuthSession: ...

    def get_session_by_token_hash(self, token_hash: str) -> AuthSession | None: ...

    def touch_session(
        self, session_id: int, *, last_seen_at: datetime, expires_at: datetime
    ) -> None: ...

    def list_sessions(self, user_id: int) -> list[AuthSession]: ...

    def delete_session(self, session_id: int, user_id: int) -> bool: ...

    def delete_session_by_token_hash(self, token_hash: str) -> None: ...

    def delete_other_sessions(self, user_id: int, keep_session_id: int) -> int: ...

    def delete_all_sessions(self, user_id: int | None = None) -> int: ...

    def prune_expired_auth_records(self, now: datetime) -> int: ...

    def create_mfa_challenge(
        self,
        *,
        token_hash: str,
        user_id: int,
        remember_me: bool,
        expires_at: datetime,
    ) -> AuthMfaChallenge: ...

    def consume_mfa_challenge(self, token_hash: str, now: datetime) -> AuthMfaChallenge | None: ...

    def delete_mfa_challenge(self, token_hash: str) -> None: ...

    def replace_recovery_codes(self, user_id: int, code_hashes: list[str]) -> None: ...

    def list_unused_recovery_codes(self, user_id: int) -> list[AuthRecoveryCode]: ...

    def mark_recovery_code_used(self, code_id: int, used_at: datetime) -> None: ...

    def create_invite(
        self,
        *,
        token_hash: str,
        email: str,
        role: UserRole,
        created_by_user_id: int | None,
        created_at: datetime,
        expires_at: datetime,
    ) -> AuthInvite: ...

    def get_invite_by_token_hash(self, token_hash: str) -> AuthInvite | None: ...

    def list_pending_invites(self, now: datetime) -> list[AuthInvite]: ...

    def mark_invite_used(self, invite_id: int, used_at: datetime) -> None: ...

    def delete_invite(self, invite_id: int) -> bool: ...

    def migrate_legacy_article_states_to_user(self, user_id: int) -> int: ...

    def create_passkey(
        self,
        *,
        user_id: int,
        credential_id: str,
        public_key: bytes,
        sign_count: int,
        transports: list[str],
        aaguid: str,
        label: str,
        created_at: datetime,
    ) -> AuthPasskey: ...

    def list_passkeys(self, user_id: int) -> list[AuthPasskey]: ...

    def count_passkeys(self, user_id: int) -> int: ...

    def get_passkey_by_credential_id(self, credential_id: str) -> AuthPasskey | None: ...

    def update_passkey_usage(
        self,
        passkey_id: int,
        *,
        sign_count: int,
        last_used_at: datetime,
    ) -> None: ...

    def delete_passkey(self, passkey_id: int, user_id: int) -> bool: ...

    def delete_all_passkeys(self, user_id: int) -> int: ...

    def create_webauthn_challenge(
        self,
        *,
        token_hash: str,
        user_id: int | None,
        purpose: str,
        challenge_b64: str,
        remember_me: bool,
        expires_at: datetime,
    ) -> AuthWebAuthnChallenge: ...

    def pop_webauthn_challenge(
        self,
        token_hash: str,
        *,
        purpose: str,
        now: datetime,
    ) -> AuthWebAuthnChallenge | None: ...

    def increment_mfa_challenge_attempts(self, token_hash: str) -> int: ...

    def get_user_preferences(self, user_id: int) -> UserPreferences | None: ...

    def upsert_user_preferences(
        self,
        user_id: int,
        *,
        show_article_preview: bool | None,
        auto_mark_read_mode: str | None,
        auto_mark_read_delay_seconds: int | None,
        mobile_after_mark_read: str | None,
        share_button_action: str | None = None,
        updated_at: datetime,
    ) -> UserPreferences: ...

    def get_daily_input_tokens(self, usage_date: str) -> int: ...

    def add_daily_token_usage(
        self,
        usage_date: str,
        *,
        input_tokens: int,
        output_tokens: int,
        updated_at: datetime,
    ) -> int: ...

    def close(self) -> None: ...


class Renderer(Protocol):
    """Renders Reading, Settings, Diagnostics, and Login pages to HTML."""

    def render_issue(
        self,
        view: IssueView | None,
        *,
        issues: list[Issue] | None = None,
        max_issues_retained: int = 10,
        header_status: HeaderStatus | None = None,
        current_user: AuthUser | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str: ...

    def render_archive(self, view: ArchiveView) -> str: ...

    def render_articles(
        self,
        view: ArticlesView,
        *,
        header_status: HeaderStatus | None = None,
        current_user: AuthUser | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str: ...

    def render_settings(
        self,
        config: AppConfig,
        *,
        section: str = "feeds",
        sections: list[SettingSection] | None = None,
        message: str | None = None,
        error: str | None = None,
        backups: list[str] | None = None,
        read_only: bool = False,
        header_status: HeaderStatus | None = None,
        feed_icons: dict[str, ResolvedIcon] | None = None,
        group_icons: dict[str, ResolvedIcon] | None = None,
        current_user: AuthUser | None = None,
        security_ctx: dict[str, Any] | None = None,
        users_ctx: dict[str, Any] | None = None,
        diagnostics_ctx: dict[str, Any] | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str: ...

    def render_diagnostics(
        self,
        view: DiagnosticsView,
        *,
        level_filter: str = "ALL",
        query: str = "",
        header_status: HeaderStatus | None = None,
        current_user: AuthUser | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str: ...

    def render_login(
        self,
        *,
        error: str | None = None,
        email: str = "",
        csrf_token: str = "",
        csp_nonce: str = "",
        passkey_available: bool = False,
    ) -> str: ...

    def render_login_totp(
        self,
        *,
        error: str | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str: ...

    def render_invite_accept(
        self,
        *,
        email: str,
        role: UserRole,
        token: str,
        error: str | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str: ...


class PasswordHasher(Protocol):
    """Memory-hard password hashing port."""

    def hash(self, password: str) -> str: ...

    def verify(self, password: str, password_hash: str) -> bool: ...

    def needs_rehash(self, password_hash: str) -> bool: ...


class SecretCipher(Protocol):
    """Authenticated encryption for secrets at rest & HMAC CSRF signing."""

    def encrypt(self, plaintext: str, *, aad: str) -> str: ...

    def decrypt(self, ciphertext: str, *, aad: str) -> str: ...

    def sign_csrf(self, nonce: str) -> str: ...

    def verify_csrf(self, token: str) -> bool: ...


class Scheduler(Protocol):
    """Schedules periodic pipeline runs."""

    def start(self, job: Callable[[], Coroutine[Any, Any, None]]) -> None: ...

    def stop(self) -> None: ...

    def next_run_at(self) -> datetime | None: ...


class ImageProcessor(Protocol):
    """Normalizes/compresses downloaded article images and icons before storage."""

    def process(
        self,
        data: bytes,
        content_type: str,
        *,
        max_dimension: int | None = None,
    ) -> tuple[str, bytes] | None: ...

    def process_article_image(
        self,
        data: bytes,
        content_type: str,
        *,
        max_dimension: int | None = None,
        min_dimension: int = 80,
    ) -> ProcessedImage | None: ...


class PasskeyVerifier(Protocol):
    """WebAuthn/FIDO2 passkey registration and authentication verifier."""

    def generate_registration_options(
        self,
        *,
        rp_id: str,
        rp_name: str,
        user_id: int,
        user_email: str,
        user_display_name: str,
        existing_credential_ids: list[str],
    ) -> tuple[str, str]: ...

    def verify_registration(
        self,
        *,
        credential_json: str,
        expected_challenge_b64: str,
        expected_rp_id: str,
        expected_origin: str,
    ) -> VerifiedPasskeyRegistration: ...

    def generate_authentication_options(
        self,
        *,
        rp_id: str,
        allowed_credential_ids: list[str] | None = None,
    ) -> tuple[str, str]: ...

    def verify_authentication(
        self,
        *,
        credential_json: str,
        expected_challenge_b64: str,
        expected_rp_id: str,
        expected_origin: str,
        credential_public_key: bytes,
        credential_current_sign_count: int,
    ) -> VerifiedPasskeyAuthentication: ...
