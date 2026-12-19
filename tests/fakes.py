"""Test doubles implementing rss_distill ports."""

from collections.abc import Callable, Coroutine
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypeVar, cast

from pydantic import BaseModel

from rss_distill.config import AppConfig
from rss_distill.core.canonical import article_uuid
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
    AutoMarkReadMode,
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
    MobileAfterMarkRead,
    ModelTokenUsage,
    NewArticle,
    ParsedFeed,
    ResolvedIcon,
    Run,
    RunStatus,
    RunTrigger,
    SettingSection,
    ShareButtonAction,
    Story,
    UserPreferences,
    UserRole,
    VerifiedPasskeyAuthentication,
    VerifiedPasskeyRegistration,
)
from rss_distill.ports import HttpError, LLMOutputError, LLMProvider, PasskeyError

T = TypeVar("T", bound=BaseModel)


class FixedClock:
    """Advanceable UTC clock for deterministic tests."""

    def __init__(self, initial: datetime | None = None) -> None:
        self._now = initial or datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        """Return the current fixed UTC datetime."""
        return self._now

    def advance(self, **kwargs: float) -> datetime:
        """Advance the clock by a timedelta."""
        self._now = self._now + timedelta(**kwargs)
        return self._now


class FakeHttpClient:
    """In-memory HttpClient backed by a URL -> HttpResponse | Exception map."""

    def __init__(self, responses: dict[str, HttpResponse | Exception] | None = None) -> None:
        self._responses: dict[str, HttpResponse | Exception] = responses or {}

    def get(self, url: str, headers: dict[str, str] | None = None) -> HttpResponse:
        """Return configured response or raise HttpError."""
        if url not in self._responses:
            raise HttpError(f"No fake response configured for {url}")
        result = self._responses[url]
        if isinstance(result, Exception):
            raise result
        return result


class FakeFeedParser:
    """Stub FeedParser returning a preconfigured ParsedFeed."""

    def __init__(self, feed: ParsedFeed | None = None) -> None:
        self._feed = feed or ParsedFeed(title="Fake Feed", entries=[])

    def parse(self, body: bytes, base_url: str) -> ParsedFeed:
        """Return the configured ParsedFeed."""
        return self._feed


class FakeExtractor:
    """Stub ContentExtractor returning entry summary or a fixed string."""

    def __init__(self, method: str = "fake") -> None:
        self._method = method

    def extract(self, entry: FeedEntry, http: Any) -> Extraction:
        """Return Extraction from entry content/summary."""
        text = entry.content or entry.summary or entry.title
        return Extraction(text=text, method=self._method, image_url=entry.image_url)


class NoopDeduplicator:
    """Deduplicator that treats every candidate as unique."""

    def dedupe(self, candidates: list[Article], recent: list[Article]) -> DedupeResult:
        """Return single-item groups and no repeats."""
        return DedupeResult(groups=[[a.id] for a in candidates], repeat_ids=[])


class FakeLLMProvider:
    """Scripted LLMProvider for deterministic tests."""

    name: str = "fake"

    def __init__(
        self,
        responses: list[BaseModel | Exception] | None = None,
        *,
        model: str = "fake-model",
    ) -> None:
        self._responses = list(responses or [])
        self._model = model
        self.calls: list[LLMRequest[Any]] = []

    def generate(self, req: LLMRequest[T]) -> LLMResponse[T]:
        """Pop the next scripted response or raise."""
        self.calls.append(req)
        if not self._responses:
            raise LLMOutputError("FakeLLMProvider has no more scripted responses")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if not isinstance(item, req.output_schema):
            raise LLMOutputError(
                f"Scripted response {type(item).__name__} "
                f"does not match {req.output_schema.__name__}"
            )
        return LLMResponse(
            output=item,
            provider=self.name,
            model=self._model,
            input_tokens=10,
            output_tokens=10,
        )


class FakeModelRouter:
    """ModelRouter returning a single configured LLMProvider."""

    def __init__(self, provider: LLMProvider) -> None:
        self._provider = provider

    def for_task(self, task: LLMTask) -> LLMProvider:
        """Return the configured provider."""
        return self._provider


class FakeCompressor:
    """Stub Compressor turning each article into a passthrough-like Story."""

    def compress(self, batch: list[Article], context: CompressionContext) -> CompressionResult:
        """Return one Story per article."""
        stories = [
            Story(
                headline=a.title,
                category="General",
                tldr=a.summary or a.title,
                key_points=[],
                primary_article_id=a.id,
                covered_article_ids=[a.id],
                kind="new",
            )
            for a in batch
        ]
        return CompressionResult(
            stories=stories,
            uncovered_ids=[],
            repeat_ids=[],
            models_used="fake/fake-model",
            prompt_version="v1",
            input_tokens=0,
            output_tokens=0,
        )


class FakeRepository:
    """In-memory Repository for unit and contract tests."""

    def __init__(self) -> None:
        self._accounts: dict[int, Account] = {
            1: Account(
                id=1,
                slug="default",
                display_name="Default",
                created_at=datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
            )
        }
        self._feeds: dict[int, Feed] = {}
        self._articles: dict[int, Article] = {}
        self._images: dict[int, list[ArticleImage]] = {}
        self._cached_icons: dict[str, CachedIcon] = {}
        self._issues: dict[int, Issue] = {}
        self._issue_stories: dict[int, list[Story]] = {}
        self._runs: dict[int, Run] = {}
        self._user_states: dict[tuple[int, int], tuple[datetime | None, datetime | None]] = {}
        self._auth_users: dict[int, AuthUser] = {}
        self._auth_sessions: dict[int, AuthSession] = {}
        self._auth_mfa_challenges: dict[str, AuthMfaChallenge] = {}
        self._auth_recovery_codes: dict[int, AuthRecoveryCode] = {}
        self._auth_invites: dict[int, AuthInvite] = {}
        self._auth_passkeys: dict[int, AuthPasskey] = {}
        self._auth_webauthn_challenges: dict[str, AuthWebAuthnChallenge] = {}
        self._user_preferences: dict[int, UserPreferences] = {}
        self._llm_daily_usage: dict[str, tuple[int, int, datetime]] = {}
        self._next_id = 2

    def _alloc_id(self) -> int:
        val = self._next_id
        self._next_id += 1
        return val

    @contextmanager
    def transaction(self) -> Any:
        """No-op transaction context manager."""
        yield

    def upsert_account(self, slug: str, display_name: str, created_at: datetime) -> Account:
        """Insert or update an account by slug."""
        for acc in self._accounts.values():
            if acc.slug == slug:
                updated = acc.model_copy(update={"display_name": display_name})
                self._accounts[acc.id] = updated
                return updated
        acc_id = self._alloc_id()
        acc = Account(id=acc_id, slug=slug, display_name=display_name, created_at=created_at)
        self._accounts[acc_id] = acc
        return acc

    def get_account(self, slug: str) -> Account | None:
        """Return an account by slug, or None."""
        for acc in self._accounts.values():
            if acc.slug == slug:
                return acc
        return None

    def list_accounts(self) -> list[Account]:
        """Return all accounts ordered by id."""
        return sorted(self._accounts.values(), key=lambda a: a.id)

    def upsert_feed(self, url: str, name: str, category: str) -> Feed:
        """Insert or update a feed by URL."""
        for feed in self._feeds.values():
            if feed.url == url:
                updated = feed.model_copy(update={"name": name, "category": category})
                self._feeds[feed.id] = updated
                return updated
        feed_id = self._alloc_id()
        feed = Feed(id=feed_id, url=url, name=name, category=category)
        self._feeds[feed_id] = feed
        return feed

    def list_feeds(self) -> list[Feed]:
        """Return all feeds."""
        return list(self._feeds.values())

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
    ) -> None:
        """Update feed fetch metadata."""
        feed = self._feeds[feed_id]
        self._feeds[feed_id] = feed.model_copy(
            update={
                "etag": etag,
                "last_modified": last_modified,
                "bootstrapped": bootstrapped,
                "consecutive_failures": consecutive_failures,
                "last_error": last_error,
                "last_checked_at": last_checked_at,
            }
        )

    def is_article_known(self, feed_id: int, guid: str, url_hash: str) -> bool:
        """Check if an article is already known by url_hash or (feed_id, guid)."""
        return any(
            a.url_hash == url_hash or (a.feed_id == feed_id and a.guid == guid)
            for a in self._articles.values()
        )

    def insert_articles(self, articles: list[NewArticle]) -> list[Article]:
        """Insert new articles, skipping duplicates."""
        inserted: list[Article] = []
        for item in articles:
            if self.is_article_known(item.feed_id, item.guid, item.url_hash):
                continue
            art_id = self._alloc_id()
            art = Article(
                id=art_id,
                feed_id=item.feed_id,
                guid=item.guid,
                canonical_url=item.canonical_url,
                url_hash=item.url_hash,
                uuid=item.uuid or article_uuid(item.canonical_url),
                title=item.title,
                summary=item.summary,
                rss_content=item.rss_content,
                rss_text=item.rss_text or item.rss_content or item.summary,
                image_url=item.image_url,
                published_at=item.published_at,
                discovered_at=item.discovered_at,
                read_at=item.read_at,
                saved_at=item.saved_at,
                status=item.status,
                ignore_reason=item.ignore_reason,
            )
            self._articles[art_id] = art
            inserted.append(art)
        if inserted:
            self._refresh_feed_stats({a.feed_id for a in inserted})
        return inserted

    def _project_for_user(self, art: Article, user_id: int | None) -> Article:
        if user_id is None:
            return art
        read_at, saved_at = self._user_states.get((user_id, art.id), (None, None))
        return art.model_copy(update={"read_at": read_at, "saved_at": saved_at})

    def get_article(self, article_id: int, *, user_id: int | None = None) -> Article | None:
        """Return a single article by id, or None."""
        art = self._articles.get(article_id)
        return self._project_for_user(art, user_id) if art is not None else None

    def list_pending_articles(self, limit: int) -> list[Article]:
        """Return pending articles newest first."""
        pending = [a for a in self._articles.values() if a.status == "pending"]
        pending.sort(key=lambda a: a.discovered_at, reverse=True)
        return pending[:limit]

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
    ) -> list[Article]:
        """Return articles matching optional timestamp, feed, and processing filters."""
        if feed_ids is not None and not feed_ids:
            return []
        items = [self._project_for_user(a, user_id) for a in self._articles.values()]
        if from_ts is not None:
            items = [a for a in items if (a.published_at or a.discovered_at) >= from_ts]
        if to_ts is not None:
            items = [a for a in items if (a.published_at or a.discovered_at) <= to_ts]
        if feed_id is not None:
            items = [a for a in items if a.feed_id == feed_id]
        elif feed_ids is not None:
            allowed = set(feed_ids)
            items = [a for a in items if a.feed_id in allowed]
        if only_unextracted:
            items = [a for a in items if a.extracted_text is None]
        if only_uncompressed:
            items = [a for a in items if a.compressed_text is None]
        if only_saved:
            items = [a for a in items if a.saved_at is not None]
        if only_unread:
            items = [a for a in items if a.read_at is None]
        elif read_since is not None:
            items = [a for a in items if a.read_at is None or a.read_at >= read_since]
        if not include_ignored:
            items = [a for a in items if a.status != "ignored"]
        else:
            items = [a for a in items if a.ignore_reason != "blocked"]
        reverse = sort_order != "oldest"
        if only_saved:
            items.sort(
                key=lambda a: (a.saved_at or a.discovered_at, a.id),
                reverse=reverse,
            )
        else:
            items.sort(key=lambda a: ((a.published_at or a.discovered_at), a.id), reverse=reverse)
        return items[offset : offset + limit]

    def _refresh_feed_stats(self, feed_ids: set[int] | None = None) -> None:
        targets = feed_ids if feed_ids is not None else set(self._feeds.keys())
        for fid in targets:
            feed = self._feeds.get(fid)
            if feed is None:
                continue
            arts = [
                a
                for a in self._articles.values()
                if a.feed_id == fid and a.ignore_reason != "blocked"
            ]
            total = len(arts)
            read_cnt = sum(1 for a in arts if a.read_at is not None)
            extracted_cnt = sum(1 for a in arts if a.extracted_text is not None)
            compressed_cnt = sum(1 for a in arts if a.compressed_text is not None)
            self._feeds[fid] = feed.model_copy(
                update={
                    "article_count": total,
                    "read_count": read_cnt,
                    "unread_count": total - read_cnt,
                    "extracted_count": extracted_cnt,
                    "unextracted_count": total - extracted_cnt,
                    "compressed_count": compressed_cnt,
                    "uncompressed_count": total - compressed_cnt,
                }
            )

    def count_articles_by_feed(
        self,
        *,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
        only_unread: bool = False,
        read_since: datetime | None = None,
        include_ignored: bool = True,
        user_id: int | None = None,
    ) -> dict[int, FeedArticleCounts]:
        """Return {feed_id: FeedArticleCounts} within optional range."""
        counts: dict[int, list[int]] = {}
        for raw_art in self._articles.values():
            art = self._project_for_user(raw_art, user_id)
            if not include_ignored:
                if art.status == "ignored":
                    continue
            elif art.ignore_reason == "blocked":
                continue
            ts = art.published_at or art.discovered_at
            if from_ts is not None and ts < from_ts:
                continue
            if to_ts is not None and ts > to_ts:
                continue
            if only_unread and art.read_at is not None:
                continue
            if (
                not only_unread
                and read_since is not None
                and art.read_at is not None
                and art.read_at < read_since
            ):
                continue
            entry = counts.setdefault(art.feed_id, [0, 0, 0, 0])
            entry[0] += 1
            if art.read_at is not None:
                entry[1] += 1
            if art.extracted_text is not None:
                entry[2] += 1
            if art.compressed_text is not None:
                entry[3] += 1
        return {
            fid: FeedArticleCounts(
                total=c[0],
                read=c[1],
                unread=c[0] - c[1],
                extracted=c[2],
                unextracted=c[0] - c[2],
                compressed=c[3],
                uncompressed=c[0] - c[3],
            )
            for fid, c in counts.items()
        }

    def count_unread_articles(self, *, user_id: int | None = None) -> int:
        """Return total unread articles across all feeds."""
        if user_id is None:
            return sum(f.unread_count for f in self._feeds.values())
        return sum(
            1
            for a in self._articles.values()
            if a.ignore_reason != "blocked" and self._project_for_user(a, user_id).read_at is None
        )

    def count_saved_articles(self, *, user_id: int | None = None) -> int:
        """Return total saved articles (excluding blocked)."""
        return sum(
            1
            for a in self._articles.values()
            if a.ignore_reason != "blocked"
            and self._project_for_user(a, user_id).saved_at is not None
        )

    def count_saved_articles_by_feed(self, *, user_id: int | None = None) -> dict[int, int]:
        """Return {feed_id: saved_count} for feeds with at least one saved article."""
        counts: dict[int, int] = {}
        for raw_art in self._articles.values():
            art = self._project_for_user(raw_art, user_id)
            if art.saved_at is not None and art.ignore_reason != "blocked":
                counts[art.feed_id] = counts.get(art.feed_id, 0) + 1
        return counts

    def set_article_saved(
        self, article_id: int, saved_at: datetime | None, *, user_id: int | None = None
    ) -> Article | None:
        """Set or clear an article's saved_at timestamp."""
        art = self._articles.get(article_id)
        if art is None:
            return None
        if user_id is None:
            updated = art.model_copy(update={"saved_at": saved_at})
            self._articles[article_id] = updated
            return updated
        cur_read, _ = self._user_states.get((user_id, article_id), (None, None))
        self._user_states[(user_id, article_id)] = (cur_read, saved_at)
        return self._project_for_user(art, user_id)

    def set_article_read(
        self, article_id: int, read_at: datetime | None, *, user_id: int | None = None
    ) -> Article | None:
        """Set or clear an article's read_at timestamp."""
        art = self._articles.get(article_id)
        if art is None:
            return None
        if user_id is None:
            updated = art.model_copy(update={"read_at": read_at})
            self._articles[article_id] = updated
            self._refresh_feed_stats({art.feed_id})
            return updated
        _, cur_saved = self._user_states.get((user_id, article_id), (None, None))
        self._user_states[(user_id, article_id)] = (read_at, cur_saved)
        return self._project_for_user(art, user_id)

    def mark_articles_read(
        self,
        read_at: datetime,
        *,
        feed_id: int | None = None,
        feed_ids: list[int] | None = None,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
        user_id: int | None = None,
    ) -> int:
        """Mark unread articles as read within optional feed and time range."""
        if feed_ids is not None and not feed_ids:
            return 0
        allowed_feeds = set(feed_ids) if feed_ids is not None else None
        updated_count = 0
        affected_feeds: set[int] = set()
        for aid, raw_art in list(self._articles.items()):
            art = self._project_for_user(raw_art, user_id)
            if art.read_at is not None or art.ignore_reason == "blocked":
                continue
            if feed_id is not None and art.feed_id != feed_id:
                continue
            if allowed_feeds is not None and art.feed_id not in allowed_feeds:
                continue
            ts = art.published_at or art.discovered_at
            if from_ts is not None and ts < from_ts:
                continue
            if to_ts is not None and ts > to_ts:
                continue
            if user_id is None:
                self._articles[aid] = raw_art.model_copy(update={"read_at": read_at})
                affected_feeds.add(art.feed_id)
            else:
                _, cur_saved = self._user_states.get((user_id, aid), (None, None))
                self._user_states[(user_id, aid)] = (read_at, cur_saved)
            updated_count += 1
        if affected_feeds and user_id is None:
            self._refresh_feed_stats(affected_feeds)
        return updated_count

    def list_recent_delivered_articles(self, since: datetime) -> list[Article]:
        """Return delivered articles discovered at or after `since`."""
        return [
            a
            for a in self._articles.values()
            if a.status == "delivered" and a.discovered_at >= since
        ]

    def update_article_extraction(
        self,
        article_id: int,
        *,
        extracted_text: str | None,
        extraction_method: str | None,
        attempts: int,
        image_url: str | None = None,
    ) -> None:
        """Update extracted text, attempts, and optional image_url."""
        art = self._articles[article_id]
        self._articles[article_id] = art.model_copy(
            update={
                "extracted_text": extracted_text,
                "extraction_method": extraction_method,
                "attempts": attempts,
                "image_url": image_url if image_url is not None else art.image_url,
            }
        )
        self._refresh_feed_stats({art.feed_id})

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
    ) -> int:
        """Persist binary image data for an article and mark has_image=True."""
        imgs = self._images.setdefault(article_id, [])
        for idx, existing in enumerate(imgs):
            if existing.source_url == source_url:
                updated_img = ArticleImage(
                    id=existing.id,
                    article_id=article_id,
                    position=position,
                    source_url=source_url,
                    alt_text=alt_text,
                    width=width,
                    height=height,
                    content_type=content_type,
                    data=data,
                    size_bytes=len(data),
                    content_hash=content_hash,
                    phash=phash,
                )
                imgs[idx] = updated_img
                image_id = existing.id
                break
        else:
            image_id = self._alloc_id()
            imgs.append(
                ArticleImage(
                    id=image_id,
                    article_id=article_id,
                    position=position,
                    source_url=source_url,
                    alt_text=alt_text,
                    width=width,
                    height=height,
                    content_type=content_type,
                    data=data,
                    size_bytes=len(data),
                    content_hash=content_hash,
                    phash=phash,
                )
            )
        art = self._articles[article_id]
        next_url = source_url if position == 0 or art.image_url is None else art.image_url
        self._articles[article_id] = art.model_copy(
            update={"image_url": next_url, "has_image": True}
        )
        return image_id

    def get_article_image(self, article_id: int) -> ArticleImage | None:
        """Return persisted lead binary image for an article, or None."""
        imgs = self._images.get(article_id, [])
        if not imgs:
            return None
        return min(imgs, key=lambda img: (img.position, img.id))

    def get_article_image_by_id(self, article_id: int, image_id: int) -> ArticleImage | None:
        """Return a specific persisted binary image for an article, or None."""
        for img in self._images.get(article_id, []):
            if img.id == image_id:
                return img
        return None

    def list_article_images_meta(self, article_id: int) -> list[ArticleImageMeta]:
        """Return ordered image metadata (without binary blobs) for an article."""
        imgs = sorted(self._images.get(article_id, []), key=lambda img: (img.position, img.id))
        return [
            ArticleImageMeta(
                id=img.id,
                article_id=img.article_id,
                position=img.position,
                source_url=img.source_url,
                alt_text=img.alt_text,
                width=img.width,
                height=img.height,
                content_type=img.content_type,
                size_bytes=img.size_bytes,
                content_hash=img.content_hash,
                phash=img.phash,
            )
            for img in imgs
        ]

    def count_article_images_bulk(self, article_ids: list[int]) -> dict[int, int]:
        """Return image counts keyed by article_id for the given article IDs."""
        return {aid: len(imgs) for aid in article_ids if (imgs := self._images.get(aid))}

    def update_feed_icon(
        self,
        feed_id: int,
        *,
        icon_key: str | None,
        checked_at: datetime,
    ) -> None:
        """Persist feed icon key + check timestamp and clean up superseded feed icons."""
        feed = self._feeds[feed_id]
        self._feeds[feed_id] = feed.model_copy(
            update={"icon_key": icon_key, "icon_checked_at": checked_at}
        )
        prefix = f"feed:{feed_id}:"
        for key in list(self._cached_icons):
            if key.startswith(prefix) and key != icon_key:
                del self._cached_icons[key]

    def save_cached_icon(
        self,
        icon_key: str,
        *,
        source_url: str | None,
        content_type: str,
        data: bytes,
        updated_at: datetime,
    ) -> None:
        """Insert or replace a cached icon blob."""
        self._cached_icons[icon_key] = CachedIcon(
            icon_key=icon_key,
            source_url=source_url,
            content_type=content_type,
            data=data,
            size_bytes=len(data),
            updated_at=updated_at,
        )

    def get_cached_icon(self, icon_key: str) -> CachedIcon | None:
        """Return a cached icon by key, or None if absent."""
        return self._cached_icons.get(icon_key)

    def list_cached_icon_keys(self) -> set[str]:
        """Return all icon keys currently stored."""
        return set(self._cached_icons.keys())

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
    ) -> None:
        """Persist per-article compressed text, metadata, and token usage."""
        art = self._articles[article_id]
        self._articles[article_id] = art.model_copy(
            update={
                "compressed_text": compressed_text,
                "compressed_at": compressed_at,
                "compression_provider": provider,
                "compression_model": model,
                "compression_input_tokens": input_tokens,
                "compression_output_tokens": output_tokens,
            }
        )
        self._refresh_feed_stats({art.feed_id})

    def mark_articles_ignored(self, article_ids: list[int], reason: str) -> None:
        """Mark articles as ignored."""
        for art_id in article_ids:
            art = self._articles[art_id]
            self._articles[art_id] = art.model_copy(
                update={"status": "ignored", "ignore_reason": reason}
            )

    def increment_article_attempts(self, article_ids: list[int]) -> None:
        """Increment attempts on articles."""
        for art_id in article_ids:
            art = self._articles[art_id]
            self._articles[art_id] = art.model_copy(update={"attempts": art.attempts + 1})

    def create_run(
        self,
        trigger: RunTrigger,
        started_at: datetime,
        *,
        account_id: int = 1,
        request_id: str | None = None,
    ) -> Run:
        """Create a new running Run record."""
        run_id = self._alloc_id()
        run = Run(
            id=run_id,
            trigger=trigger,
            started_at=started_at,
            status="running",
            account_id=account_id,
            request_id=request_id,
        )
        self._runs[run_id] = run
        return run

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
    ) -> None:
        """Finish a Run record."""
        run = self._runs[run_id]
        self._runs[run_id] = run.model_copy(
            update={
                "finished_at": finished_at,
                "status": status,
                "feeds_ok": feeds_ok,
                "feeds_failed": feeds_failed,
                "new_articles": new_articles,
                "llm_input_tokens": llm_input_tokens,
                "error": error,
            }
        )

    def list_runs(
        self,
        limit: int = 10,
        *,
        account_id: int | None = None,
        request_id: str | None = None,
    ) -> list[Run]:
        """Return recent runs newest first, optionally filtered by account/request."""
        runs = list(self._runs.values())
        if account_id is not None:
            runs = [r for r in runs if r.account_id == account_id]
        if request_id is not None:
            runs = [r for r in runs if r.request_id == request_id]
        ordered = sorted(runs, key=lambda r: (r.started_at, r.id), reverse=True)
        return ordered[:limit]

    def get_last_successful_run(self) -> Run | None:
        """Return latest 'ok' or 'partial' run."""
        ok_runs = [r for r in self._runs.values() if r.status in ("ok", "partial")]
        if not ok_runs:
            return None
        ok_runs.sort(key=lambda r: (r.finished_at or r.started_at, r.id), reverse=True)
        return ok_runs[0]

    def recover_stale_runs(self, now: datetime) -> int:
        """Mark any 'running' runs as 'failed'."""
        recovered = 0
        for rid, run in list(self._runs.items()):
            if run.status == "running":
                self._runs[rid] = run.model_copy(
                    update={
                        "status": "failed",
                        "finished_at": now,
                        "error": "Recovered stale run on startup",
                    }
                )
                recovered += 1
        return recovered

    def prune_old_runs(self, keep_latest: int) -> int:
        """Delete old runs not referenced by issues beyond `keep_latest`."""
        if keep_latest < 1:
            return 0
        referenced = {iss.run_id for iss in self._issues.values()}
        ordered = self.list_runs(limit=len(self._runs) + 1)
        removed = 0
        for run in ordered[keep_latest:]:
            if run.id not in referenced:
                self._runs.pop(run.id, None)
                removed += 1
        return removed

    def list_recent_articles(self, limit: int = 50) -> list[Article]:
        """Return recent articles newest first."""
        ordered = sorted(
            self._articles.values(), key=lambda a: (a.discovered_at, a.id), reverse=True
        )
        return ordered[:limit]

    def count_articles_by_status(self) -> ArticleCounts:
        """Return article counts grouped by status."""
        return ArticleCounts(
            pending=sum(1 for a in self._articles.values() if a.status == "pending"),
            delivered=sum(1 for a in self._articles.values() if a.status == "delivered"),
            ignored=sum(1 for a in self._articles.values() if a.status == "ignored"),
        )

    def get_token_usage_since(self, since: datetime) -> list[ModelTokenUsage]:
        """Return token usage per model since `since`."""
        totals: dict[str, tuple[int, int]] = {}
        for issue in self._issues.values():
            if issue.created_at >= since:
                prev_in, prev_out = totals.get(issue.model, (0, 0))
                totals[issue.model] = (prev_in + issue.input_tokens, prev_out + issue.output_tokens)
        return [
            ModelTokenUsage(model=m, input_tokens=in_tok, output_tokens=out_tok)
            for m, (in_tok, out_tok) in sorted(totals.items())
        ]

    def prune_article_text(self, older_than: datetime) -> int:
        """Null out extracted_text and delete old image blobs."""
        pruned = 0
        for aid, art in list(self._articles.items()):
            if art.discovered_at < older_than and art.saved_at is None:
                self._images.pop(aid, None)
                updates: dict[str, Any] = {}
                if art.has_image:
                    updates["has_image"] = False
                if art.extracted_text is not None:
                    updates["extracted_text"] = None
                    pruned += 1
                if updates:
                    self._articles[aid] = art.model_copy(update=updates)
        if pruned:
            self._refresh_feed_stats(None)
        return pruned

    def delete_old_articles(self, older_than: datetime) -> int:
        """Delete articles older than `older_than` not referenced by an Issue."""
        deleted = 0
        for aid, art in list(self._articles.items()):
            if art.discovered_at < older_than and art.issue_id is None and art.saved_at is None:
                self._articles.pop(aid, None)
                self._images.pop(aid, None)
                deleted += 1
        if deleted:
            self._refresh_feed_stats(None)
        return deleted

    def close(self) -> None:
        """No-op close for FakeRepository."""
        return None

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
    ) -> Issue:
        """Create an Issue and mark covered articles delivered."""
        issue_id = self._alloc_id()
        issue = Issue(
            id=issue_id,
            run_id=run_id,
            created_at=created_at,
            story_count=len(stories),
            provider=provider,
            model=model,
            prompt_version=prompt_version,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            account_id=account_id,
            request_id=request_id,
        )
        self._issues[issue_id] = issue
        self._issue_stories[issue_id] = list(stories)
        for story in stories:
            for art_id in story.covered_article_ids:
                if art_id in self._articles:
                    self._articles[art_id] = self._articles[art_id].model_copy(
                        update={"status": "delivered", "issue_id": issue_id}
                    )
        return issue

    def get_issue(self, issue_id: int) -> IssueView | None:
        """Return IssueView or None."""
        issue = self._issues.get(issue_id)
        if issue is None:
            return None
        stories = self._issue_stories[issue_id]
        articles_by_id = {
            art_id: self._articles[art_id]
            for story in stories
            for art_id in story.covered_article_ids
            if art_id in self._articles
        }
        return IssueView(issue=issue, stories=stories, articles_by_id=articles_by_id)

    def list_issues(
        self,
        *,
        account_id: int | None = None,
        request_id: str | None = None,
    ) -> list[Issue]:
        """Return issues newest first, optionally filtered by account/request."""
        issues = list(self._issues.values())
        if account_id is not None:
            issues = [i for i in issues if i.account_id == account_id]
        if request_id is not None:
            issues = [i for i in issues if i.request_id == request_id]
        return sorted(issues, key=lambda i: i.created_at, reverse=True)

    def mark_issue_opened(self, issue_id: int, opened_at: datetime) -> None:
        """Set opened_at if not already set."""
        issue = self._issues[issue_id]
        if issue.opened_at is None:
            self._issues[issue_id] = issue.model_copy(update={"opened_at": opened_at})

    def prune_old_issues(self, keep_latest: int) -> int:
        """Delete issues beyond the newest `keep_latest`."""
        ordered = self.list_issues()
        to_drop = ordered[keep_latest:]
        for issue in to_drop:
            self._issues.pop(issue.id, None)
            self._issue_stories.pop(issue.id, None)
        return len(to_drop)

    def get_auth_user_by_email(self, email: str) -> AuthUser | None:
        """Return an auth user by normalized email, or None."""
        norm = email.strip().lower()
        for user in self._auth_users.values():
            if user.email == norm:
                return user
        return None

    def get_auth_user_by_id(self, user_id: int) -> AuthUser | None:
        """Return an auth user by id, or None."""
        return self._auth_users.get(user_id)

    def get_primary_auth_user(self) -> AuthUser | None:
        """Return the first created auth user, or None."""
        if not self._auth_users:
            return None
        return self._auth_users[min(self._auth_users.keys())]

    def list_auth_users(self) -> list[AuthUser]:
        """Return all auth users ordered by id."""
        return [self._auth_users[k] for k in sorted(self._auth_users.keys())]

    def create_auth_user(
        self,
        *,
        email: str,
        password_hash: str,
        role: UserRole,
        created_at: datetime,
        display_name: str = "",
        must_change_password: bool = False,
    ) -> AuthUser:
        """Insert a new auth user."""
        uid = self._alloc_id()
        user = AuthUser(
            id=uid,
            email=email.strip().lower(),
            display_name=display_name.strip(),
            role=role,
            is_active=True,
            password_hash=password_hash,
            must_change_password=must_change_password,
            created_at=created_at,
            updated_at=created_at,
        )
        self._auth_users[uid] = user
        return user

    def update_auth_user_credentials(
        self,
        user_id: int,
        *,
        email: str | None = None,
        display_name: str | None = None,
        password_hash: str | None = None,
        must_change_password: bool | None = None,
        updated_at: datetime,
    ) -> AuthUser:
        """Update user email, display_name, password_hash, or must_change_password."""
        user = self._auth_users[user_id]
        updates: dict[str, Any] = {"updated_at": updated_at}
        if email is not None:
            updates["email"] = email.strip().lower()
        if display_name is not None:
            updates["display_name"] = display_name.strip()
        if password_hash is not None:
            updates["password_hash"] = password_hash
        if must_change_password is not None:
            updates["must_change_password"] = must_change_password
        updated = user.model_copy(update=updates)
        self._auth_users[user_id] = updated
        return updated

    def update_auth_user_admin_fields(
        self,
        user_id: int,
        *,
        role: UserRole | None = None,
        is_active: bool | None = None,
        updated_at: datetime,
    ) -> AuthUser:
        """Update role or is_active flag on an auth user."""
        user = self._auth_users[user_id]
        updates: dict[str, Any] = {"updated_at": updated_at}
        if role is not None:
            updates["role"] = role
        if is_active is not None:
            updates["is_active"] = is_active
        updated = user.model_copy(update=updates)
        self._auth_users[user_id] = updated
        return updated

    def update_auth_user_totp(
        self,
        user_id: int,
        *,
        totp_secret_enc: str | None,
        totp_enabled: bool,
        last_totp_step: int | None = None,
        updated_at: datetime,
    ) -> AuthUser:
        """Update encrypted TOTP secret, enabled flag, and last used step."""
        user = self._auth_users[user_id]
        updated = user.model_copy(
            update={
                "totp_secret_enc": totp_secret_enc,
                "totp_enabled": totp_enabled,
                "last_totp_step": last_totp_step,
                "updated_at": updated_at,
            }
        )
        self._auth_users[user_id] = updated
        return updated

    def record_auth_failure(
        self,
        user_id: int,
        *,
        failed_attempts: int,
        locked_until: datetime | None,
        updated_at: datetime,
    ) -> None:
        """Record a failed login/TOTP attempt and optional lockout timestamp."""
        user = self._auth_users[user_id]
        self._auth_users[user_id] = user.model_copy(
            update={
                "failed_attempts": failed_attempts,
                "locked_until": locked_until,
                "updated_at": updated_at,
            }
        )

    def reset_auth_failures(self, user_id: int, updated_at: datetime) -> None:
        """Clear failed_attempts and locked_until after successful auth."""
        user = self._auth_users[user_id]
        self._auth_users[user_id] = user.model_copy(
            update={"failed_attempts": 0, "locked_until": None, "updated_at": updated_at}
        )

    def record_totp_step(self, user_id: int, step: int, updated_at: datetime) -> None:
        """Persist the latest accepted TOTP time step."""
        user = self._auth_users[user_id]
        self._auth_users[user_id] = user.model_copy(
            update={"last_totp_step": step, "updated_at": updated_at}
        )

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
    ) -> AuthSession:
        """Create a new persistent or browser-session row."""
        sid = self._alloc_id()
        sess = AuthSession(
            id=sid,
            user_id=user_id,
            token_hash=token_hash,
            remember_me=remember_me,
            user_agent=user_agent[:256],
            ip_address=ip_address[:64],
            created_at=created_at,
            last_seen_at=created_at,
            expires_at=expires_at,
        )
        self._auth_sessions[sid] = sess
        return sess

    def get_session_by_token_hash(self, token_hash: str) -> AuthSession | None:
        """Look up a session by its SHA-256 token hash."""
        for sess in self._auth_sessions.values():
            if sess.token_hash == token_hash:
                return sess
        return None

    def touch_session(
        self, session_id: int, *, last_seen_at: datetime, expires_at: datetime
    ) -> None:
        """Update last_seen_at and sliding expires_at on an active session."""
        sess = self._auth_sessions.get(session_id)
        if sess is not None:
            self._auth_sessions[session_id] = sess.model_copy(
                update={"last_seen_at": last_seen_at, "expires_at": expires_at}
            )

    def list_sessions(self, user_id: int) -> list[AuthSession]:
        """List active sessions for a user."""
        rows = [s for s in self._auth_sessions.values() if s.user_id == user_id]
        rows.sort(key=lambda s: s.last_seen_at, reverse=True)
        return rows

    def delete_session(self, session_id: int, user_id: int) -> bool:
        """Delete a single session owned by user_id."""
        sess = self._auth_sessions.get(session_id)
        if sess is not None and sess.user_id == user_id:
            del self._auth_sessions[session_id]
            return True
        return False

    def delete_session_by_token_hash(self, token_hash: str) -> None:
        """Delete a session matching token_hash."""
        for sid, sess in list(self._auth_sessions.items()):
            if sess.token_hash == token_hash:
                del self._auth_sessions[sid]

    def delete_other_sessions(self, user_id: int, keep_session_id: int) -> int:
        """Revoke all sessions for user_id except keep_session_id."""
        removed = 0
        for sid, sess in list(self._auth_sessions.items()):
            if sess.user_id == user_id and sid != keep_session_id:
                del self._auth_sessions[sid]
                removed += 1
        return removed

    def delete_all_sessions(self, user_id: int | None = None) -> int:
        """Revoke all sessions for user_id or everyone."""
        if user_id is None:
            cnt = len(self._auth_sessions)
            self._auth_sessions.clear()
            return cnt
        removed = 0
        for sid, sess in list(self._auth_sessions.items()):
            if sess.user_id == user_id:
                del self._auth_sessions[sid]
                removed += 1
        return removed

    def prune_expired_auth_records(self, now: datetime) -> int:
        """Remove expired sessions, challenges, and expired/used invites."""
        removed = 0
        for sid, sess in list(self._auth_sessions.items()):
            if sess.expires_at <= now:
                del self._auth_sessions[sid]
                removed += 1
        for tok, ch in list(self._auth_mfa_challenges.items()):
            if ch.expires_at <= now:
                del self._auth_mfa_challenges[tok]
                removed += 1
        for tok, wch in list(self._auth_webauthn_challenges.items()):
            if wch.expires_at <= now:
                del self._auth_webauthn_challenges[tok]
                removed += 1
        for iid, inv in list(self._auth_invites.items()):
            if inv.expires_at <= now or inv.used_at is not None:
                del self._auth_invites[iid]
                removed += 1
        return removed

    def create_mfa_challenge(
        self,
        *,
        token_hash: str,
        user_id: int,
        remember_me: bool,
        expires_at: datetime,
    ) -> AuthMfaChallenge:
        """Store a short-lived MFA challenge."""
        ch = AuthMfaChallenge(
            token_hash=token_hash,
            user_id=user_id,
            remember_me=remember_me,
            expires_at=expires_at,
        )
        self._auth_mfa_challenges[token_hash] = ch
        return ch

    def consume_mfa_challenge(self, token_hash: str, now: datetime) -> AuthMfaChallenge | None:
        """Look up a non-expired MFA challenge."""
        ch = self._auth_mfa_challenges.get(token_hash)
        if ch is None:
            return None
        if ch.expires_at <= now:
            del self._auth_mfa_challenges[token_hash]
            return None
        return ch

    def delete_mfa_challenge(self, token_hash: str) -> None:
        """Delete an MFA challenge once redeemed."""
        self._auth_mfa_challenges.pop(token_hash, None)

    def replace_recovery_codes(self, user_id: int, code_hashes: list[str]) -> None:
        """Replace all recovery codes for a user."""
        for cid, rc in list(self._auth_recovery_codes.items()):
            if rc.user_id == user_id:
                del self._auth_recovery_codes[cid]
        for h in code_hashes:
            cid = self._alloc_id()
            self._auth_recovery_codes[cid] = AuthRecoveryCode(id=cid, user_id=user_id, code_hash=h)

    def list_unused_recovery_codes(self, user_id: int) -> list[AuthRecoveryCode]:
        """Return unused recovery codes for a user."""
        return [
            rc
            for rc in self._auth_recovery_codes.values()
            if rc.user_id == user_id and rc.used_at is None
        ]

    def mark_recovery_code_used(self, code_id: int, used_at: datetime) -> None:
        """Mark a one-time recovery code as consumed."""
        rc = self._auth_recovery_codes.get(code_id)
        if rc is not None:
            self._auth_recovery_codes[code_id] = rc.model_copy(update={"used_at": used_at})

    def create_invite(
        self,
        *,
        token_hash: str,
        email: str,
        role: UserRole,
        created_by_user_id: int | None,
        created_at: datetime,
        expires_at: datetime,
    ) -> AuthInvite:
        """Create a single-use, time-limited user invite."""
        iid = self._alloc_id()
        inv = AuthInvite(
            id=iid,
            token_hash=token_hash,
            email=email.strip().lower(),
            role=role,
            created_by_user_id=created_by_user_id,
            created_at=created_at,
            expires_at=expires_at,
        )
        self._auth_invites[iid] = inv
        return inv

    def get_invite_by_token_hash(self, token_hash: str) -> AuthInvite | None:
        """Return an invite by token hash, or None."""
        for inv in self._auth_invites.values():
            if inv.token_hash == token_hash:
                return inv
        return None

    def list_pending_invites(self, now: datetime) -> list[AuthInvite]:
        """List unused, non-expired invites."""
        rows = [
            inv
            for inv in self._auth_invites.values()
            if inv.used_at is None and inv.expires_at > now
        ]
        rows.sort(key=lambda i: i.created_at, reverse=True)
        return rows

    def mark_invite_used(self, invite_id: int, used_at: datetime) -> None:
        """Mark an invite as redeemed."""
        inv = self._auth_invites.get(invite_id)
        if inv is not None:
            self._auth_invites[invite_id] = inv.model_copy(update={"used_at": used_at})

    def delete_invite(self, invite_id: int) -> bool:
        """Revoke/delete a pending invite."""
        return self._auth_invites.pop(invite_id, None) is not None

    def migrate_legacy_article_states_to_user(self, user_id: int) -> int:
        """Copy pre-multi-user articles.read_at/saved_at into user_article_states once."""
        migrated = 0
        for aid, art in self._articles.items():
            if (art.read_at is not None or art.saved_at is not None) and (
                user_id,
                aid,
            ) not in self._user_states:
                self._user_states[(user_id, aid)] = (art.read_at, art.saved_at)
                migrated += 1
        return migrated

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
    ) -> AuthPasskey:
        """Store a newly registered WebAuthn passkey for a user."""
        pid = self._alloc_id()
        pk = AuthPasskey(
            id=pid,
            user_id=user_id,
            credential_id=credential_id,
            public_key=public_key,
            sign_count=sign_count,
            transports=list(transports),
            aaguid=aaguid,
            label=label,
            created_at=created_at,
        )
        self._auth_passkeys[pid] = pk
        return pk

    def list_passkeys(self, user_id: int) -> list[AuthPasskey]:
        """List all registered passkeys for a user."""
        rows = [pk for pk in self._auth_passkeys.values() if pk.user_id == user_id]
        rows.sort(key=lambda p: (p.created_at, p.id), reverse=True)
        return rows

    def count_passkeys(self, user_id: int) -> int:
        """Return the number of registered passkeys for a user."""
        return sum(1 for pk in self._auth_passkeys.values() if pk.user_id == user_id)

    def get_passkey_by_credential_id(self, credential_id: str) -> AuthPasskey | None:
        """Look up a passkey by its base64url credential_id."""
        for pk in self._auth_passkeys.values():
            if pk.credential_id == credential_id:
                return pk
        return None

    def update_passkey_usage(
        self,
        passkey_id: int,
        *,
        sign_count: int,
        last_used_at: datetime,
    ) -> None:
        """Update sign_count and last_used_at after a successful passkey assertion."""
        pk = self._auth_passkeys.get(passkey_id)
        if pk is not None:
            self._auth_passkeys[passkey_id] = pk.model_copy(
                update={"sign_count": sign_count, "last_used_at": last_used_at}
            )

    def delete_passkey(self, passkey_id: int, user_id: int) -> bool:
        """Delete a passkey owned by user_id; returns True if deleted."""
        pk = self._auth_passkeys.get(passkey_id)
        if pk is None or pk.user_id != user_id:
            return False
        del self._auth_passkeys[passkey_id]
        return True

    def delete_all_passkeys(self, user_id: int) -> int:
        """Delete all passkeys for a user; returns count deleted."""
        removed = 0
        for pid, pk in list(self._auth_passkeys.items()):
            if pk.user_id == user_id:
                del self._auth_passkeys[pid]
                removed += 1
        return removed

    def create_webauthn_challenge(
        self,
        *,
        token_hash: str,
        user_id: int | None,
        purpose: str,
        challenge_b64: str,
        remember_me: bool,
        expires_at: datetime,
    ) -> AuthWebAuthnChallenge:
        """Store a short-lived WebAuthn registration or authentication challenge."""
        ch = AuthWebAuthnChallenge(
            token_hash=token_hash,
            user_id=user_id,
            purpose=cast(Literal["register", "authenticate"], purpose),
            challenge_b64=challenge_b64,
            remember_me=remember_me,
            expires_at=expires_at,
        )
        self._auth_webauthn_challenges[token_hash] = ch
        return ch

    def pop_webauthn_challenge(
        self,
        token_hash: str,
        *,
        purpose: str,
        now: datetime,
    ) -> AuthWebAuthnChallenge | None:
        """Atomically look up and delete a single-use WebAuthn challenge."""
        ch = self._auth_webauthn_challenges.get(token_hash)
        if ch is None or ch.purpose != purpose:
            return None
        del self._auth_webauthn_challenges[token_hash]
        if ch.expires_at <= now:
            return None
        return ch

    def increment_mfa_challenge_attempts(self, token_hash: str) -> int:
        """Increment and return the failed verification attempt count for an MFA challenge."""
        ch = self._auth_mfa_challenges.get(token_hash)
        if ch is None:
            return 0
        updated = ch.model_copy(update={"attempts": ch.attempts + 1})
        self._auth_mfa_challenges[token_hash] = updated
        return updated.attempts

    def get_user_preferences(self, user_id: int) -> UserPreferences | None:
        """Return stored per-user reader preferences, or None if not yet set."""
        return self._user_preferences.get(user_id)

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
    ) -> UserPreferences:
        """Create or update per-user reader preferences."""
        mode: AutoMarkReadMode | None = auto_mark_read_mode  # type: ignore[assignment]
        mobile: MobileAfterMarkRead | None = mobile_after_mark_read  # type: ignore[assignment]
        share_act: ShareButtonAction | None = share_button_action  # type: ignore[assignment]
        prefs = UserPreferences(
            user_id=user_id,
            show_article_preview=show_article_preview,
            auto_mark_read_mode=mode,
            auto_mark_read_delay_seconds=auto_mark_read_delay_seconds,
            mobile_after_mark_read=mobile,
            share_button_action=share_act,
            updated_at=updated_at,
        )
        self._user_preferences[user_id] = prefs
        return prefs

    def get_daily_input_tokens(self, usage_date: str) -> int:
        """Return total LLM input tokens recorded for usage_date (YYYY-MM-DD)."""
        entry = self._llm_daily_usage.get(usage_date)
        return entry[0] if entry is not None else 0

    def add_daily_token_usage(
        self,
        usage_date: str,
        *,
        input_tokens: int,
        output_tokens: int,
        updated_at: datetime,
    ) -> int:
        """Add token usage for usage_date and return the updated daily input_tokens total."""
        prev_in, prev_out, _ = self._llm_daily_usage.get(usage_date, (0, 0, updated_at))
        new_in = prev_in + max(0, input_tokens)
        new_out = prev_out + max(0, output_tokens)
        self._llm_daily_usage[usage_date] = (new_in, new_out, updated_at)
        return new_in


class FakePasskeyVerifier:
    """Deterministic PasskeyVerifier test double."""

    def __init__(self) -> None:
        self._counter = 0

    def generate_registration_options(
        self,
        *,
        rp_id: str,
        rp_name: str,
        user_id: int,
        user_email: str,
        user_display_name: str,
        existing_credential_ids: list[str],
    ) -> tuple[str, str]:
        """Return deterministic registration options JSON and challenge."""
        import json

        self._counter += 1
        challenge = f"fake-reg-challenge-{self._counter}"
        options = {
            "rp": {"id": rp_id, "name": rp_name},
            "user": {
                "id": str(user_id),
                "name": user_email,
                "displayName": user_display_name or user_email,
            },
            "challenge": challenge,
            "excludeCredentials": [
                {"id": cid, "type": "public-key"} for cid in existing_credential_ids
            ],
        }
        return json.dumps(options), challenge

    def verify_registration(
        self,
        *,
        credential_json: str,
        expected_challenge_b64: str,
        expected_rp_id: str,
        expected_origin: str,
    ) -> VerifiedPasskeyRegistration:
        """Validate fake registration JSON payload."""
        import json

        del expected_rp_id, expected_origin
        try:
            payload = json.loads(credential_json)
        except ValueError as exc:
            raise PasskeyError(f"Invalid credential JSON: {exc}") from exc
        if not isinstance(payload, dict) or not payload.get("id"):
            raise PasskeyError("Missing credential id")
        if "challenge" in payload and payload["challenge"] != expected_challenge_b64:
            raise PasskeyError("Challenge mismatch")
        response = payload.get("response")
        transports: list[str] = []
        if isinstance(response, dict) and isinstance(response.get("transports"), list):
            transports = [str(t) for t in response["transports"] if isinstance(t, str)]
        return VerifiedPasskeyRegistration(
            credential_id=str(payload["id"]),
            public_key=b"fake-public-key",
            sign_count=int(payload.get("sign_count", 0)),
            transports=transports,
            aaguid=str(payload.get("aaguid", "")),
        )

    def generate_authentication_options(
        self,
        *,
        rp_id: str,
        allowed_credential_ids: list[str] | None = None,
    ) -> tuple[str, str]:
        """Return deterministic authentication options JSON and challenge."""
        import json

        self._counter += 1
        challenge = f"fake-auth-challenge-{self._counter}"
        options = {
            "rpId": rp_id,
            "challenge": challenge,
            "allowCredentials": [
                {"id": cid, "type": "public-key"} for cid in (allowed_credential_ids or [])
            ],
        }
        return json.dumps(options), challenge

    def verify_authentication(
        self,
        *,
        credential_json: str,
        expected_challenge_b64: str,
        expected_rp_id: str,
        expected_origin: str,
        credential_public_key: bytes,
        credential_current_sign_count: int,
    ) -> VerifiedPasskeyAuthentication:
        """Validate fake authentication assertion JSON payload."""
        import json

        del expected_rp_id, expected_origin, credential_public_key
        try:
            payload = json.loads(credential_json)
        except ValueError as exc:
            raise PasskeyError(f"Invalid credential JSON: {exc}") from exc
        if not isinstance(payload, dict) or not payload.get("id"):
            raise PasskeyError("Missing credential id")
        if "challenge" in payload and payload["challenge"] != expected_challenge_b64:
            raise PasskeyError("Challenge mismatch")
        new_sign_count = int(payload.get("sign_count", credential_current_sign_count + 1))
        if credential_current_sign_count > 0 and new_sign_count <= credential_current_sign_count:
            raise PasskeyError("Sign count did not advance")
        return VerifiedPasskeyAuthentication(
            credential_id=str(payload["id"]),
            new_sign_count=new_sign_count,
        )


class FakePasswordHasher:
    """Fast deterministic PasswordHasher test double."""

    def hash(self, password: str) -> str:
        """Return a deterministic fake hash."""
        return f"fakehash:{password}"

    def verify(self, password: str, password_hash: str) -> bool:
        """Verify against the fake hash."""
        if not password_hash:
            return False
        return password_hash == f"fakehash:{password}"

    def needs_rehash(self, password_hash: str) -> bool:
        """Fake hashes never need rehash."""
        return not password_hash.startswith("fakehash:")


class FakeSecretCipher:
    """Deterministic SecretCipher test double."""

    def encrypt(self, plaintext: str, *, aad: str) -> str:
        """Obfuscate plaintext with AAD marker."""
        import base64

        b64 = base64.urlsafe_b64encode(plaintext.encode("utf-8")).decode("ascii")
        return f"enc:{aad}:{b64}"

    def decrypt(self, ciphertext: str, *, aad: str) -> str:
        """Unwrap plaintext and check AAD."""
        import base64

        prefix = f"enc:{aad}:"
        if not ciphertext.startswith(prefix):
            raise ValueError("Ciphertext authentication failed")
        return base64.urlsafe_b64decode(ciphertext[len(prefix) :].encode("ascii")).decode("utf-8")

    def sign_csrf(self, nonce: str) -> str:
        """Sign a CSRF nonce."""
        return f"{nonce}.fakesig"

    def verify_csrf(self, token: str) -> bool:
        """Verify a fake CSRF token."""
        return token.endswith(".fakesig") and len(token) > len(".fakesig")


class FakeRenderer:
    """Stub Renderer returning repr-like HTML."""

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
    ) -> str:
        """Render an IssueView."""
        _ = (max_issues_retained, header_status, current_user, csrf_token, csp_nonce)
        if view is None:
            return f"<html><body>No issues ({len(issues or [])})</body></html>"
        return f"<html><body>Issue {view.issue.id} ({len(view.stories)} stories)</body></html>"

    def render_archive(self, view: ArchiveView) -> str:
        """Render an ArchiveView."""
        return f"<html><body>Archive ({len(view.issues)} issues)</body></html>"

    def render_articles(
        self,
        view: ArticlesView,
        *,
        header_status: HeaderStatus | None = None,
        current_user: AuthUser | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str:
        """Render Articles."""
        _ = (header_status, current_user, csrf_token, csp_nonce)
        return f"<html><body>Articles ({len(view.feed_summaries)} feeds)</body></html>"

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
    ) -> str:
        """Render Settings."""
        _ = (
            sections,
            message,
            error,
            backups,
            read_only,
            header_status,
            feed_icons,
            group_icons,
            current_user,
            security_ctx,
            users_ctx,
            diagnostics_ctx,
            csrf_token,
            csp_nonce,
        )
        return f"<html><body>Settings ({section}, {len(config.feeds)} feeds)</body></html>"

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
    ) -> str:
        """Render Diagnostics."""
        _ = (level_filter, query, header_status, current_user, csrf_token, csp_nonce)
        return f"<html><body>Diagnostics ({len(view.logs)} logs)</body></html>"

    def render_login(
        self,
        *,
        error: str | None = None,
        email: str = "",
        csrf_token: str = "",
        csp_nonce: str = "",
        passkey_available: bool = False,
    ) -> str:
        """Render Login."""
        _ = (error, email, csrf_token, csp_nonce, passkey_available)
        return "<html><body>Login</body></html>"

    def render_login_totp(
        self,
        *,
        error: str | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str:
        """Render 2FA TOTP."""
        _ = (error, csrf_token, csp_nonce)
        return "<html><body>Login TOTP</body></html>"

    def render_invite_accept(
        self,
        *,
        email: str,
        role: UserRole,
        token: str,
        error: str | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str:
        """Render Invite Accept."""
        _ = (email, role, token, error, csrf_token, csp_nonce)
        return "<html><body>Accept Invite</body></html>"


class ManualScheduler:
    """Scheduler driven manually via tick() in tests."""

    def __init__(self) -> None:
        self._job: Callable[[], Coroutine[Any, Any, None]] | None = None
        self._running = False
        self._next_run: datetime | None = None

    def start(self, job: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Store the job and mark started."""
        self._job = job
        self._running = True

    def stop(self) -> None:
        """Mark stopped."""
        self._running = False

    def next_run_at(self) -> datetime | None:
        """Return next scheduled run time."""
        return self._next_run

    async def tick(self) -> None:
        """Run the registered job once if started."""
        if self._running and self._job is not None:
            await self._job()
