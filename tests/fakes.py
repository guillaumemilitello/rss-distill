"""Test doubles implementing rss_distill ports."""

from collections.abc import Callable, Coroutine
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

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
    ResolvedIcon,
    Run,
    RunStatus,
    RunTrigger,
    SettingSection,
    Story,
)
from rss_distill.ports import HttpError, LLMOutputError, LLMProvider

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

    def get_article(self, article_id: int) -> Article | None:
        """Return a single article by id, or None."""
        return self._articles.get(article_id)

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
    ) -> list[Article]:
        """Return articles matching optional timestamp, feed, and processing filters."""
        if feed_ids is not None and not feed_ids:
            return []
        items = list(self._articles.values())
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
    ) -> dict[int, FeedArticleCounts]:
        """Return {feed_id: FeedArticleCounts} within optional range."""
        counts: dict[int, list[int]] = {}
        for art in self._articles.values():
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

    def count_unread_articles(self) -> int:
        """Return total unread articles across all feeds."""
        return sum(f.unread_count for f in self._feeds.values())

    def count_saved_articles(self) -> int:
        """Return total saved articles (excluding blocked)."""
        return sum(
            1
            for a in self._articles.values()
            if a.saved_at is not None and a.ignore_reason != "blocked"
        )

    def count_saved_articles_by_feed(self) -> dict[int, int]:
        """Return {feed_id: saved_count} for feeds with at least one saved article."""
        counts: dict[int, int] = {}
        for art in self._articles.values():
            if art.saved_at is not None and art.ignore_reason != "blocked":
                counts[art.feed_id] = counts.get(art.feed_id, 0) + 1
        return counts

    def set_article_saved(self, article_id: int, saved_at: datetime | None) -> Article | None:
        """Set or clear an article's saved_at timestamp."""
        art = self._articles.get(article_id)
        if art is None:
            return None
        updated = art.model_copy(update={"saved_at": saved_at})
        self._articles[article_id] = updated
        return updated

    def set_article_read(self, article_id: int, read_at: datetime | None) -> Article | None:
        """Set or clear an article's read_at timestamp."""
        art = self._articles.get(article_id)
        if art is None:
            return None
        updated = art.model_copy(update={"read_at": read_at})
        self._articles[article_id] = updated
        self._refresh_feed_stats({art.feed_id})
        return updated

    def mark_articles_read(
        self,
        read_at: datetime,
        *,
        feed_id: int | None = None,
        feed_ids: list[int] | None = None,
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
    ) -> int:
        """Mark unread articles as read within optional feed and time range."""
        if feed_ids is not None and not feed_ids:
            return 0
        allowed_feeds = set(feed_ids) if feed_ids is not None else None
        updated_count = 0
        affected_feeds: set[int] = set()
        for aid, art in list(self._articles.items()):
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
            self._articles[aid] = art.model_copy(update={"read_at": read_at})
            affected_feeds.add(art.feed_id)
            updated_count += 1
        if affected_feeds:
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


class FakeRenderer:
    """Stub Renderer returning repr-like HTML."""

    def render_issue(
        self,
        view: IssueView | None,
        *,
        issues: list[Issue] | None = None,
        max_issues_retained: int = 10,
        header_status: HeaderStatus | None = None,
    ) -> str:
        """Render an IssueView."""
        _ = (max_issues_retained, header_status)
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
    ) -> str:
        """Render Articles."""
        _ = header_status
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
    ) -> str:
        """Render Settings."""
        _ = (sections, message, error, backups, read_only, header_status, feed_icons, group_icons)
        return f"<html><body>Settings ({section}, {len(config.feeds)} feeds)</body></html>"

    def render_diagnostics(
        self,
        view: DiagnosticsView,
        *,
        level_filter: str = "ALL",
        query: str = "",
        header_status: HeaderStatus | None = None,
    ) -> str:
        """Render Diagnostics."""
        _ = (level_filter, query, header_status)
        return f"<html><body>Diagnostics ({len(view.logs)} logs)</body></html>"

    def render_login(self, *, error: str | None = None) -> str:
        """Render Login."""
        _ = error
        return "<html><body>Login</body></html>"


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
