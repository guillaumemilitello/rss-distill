"""Contract tests for the Repository port."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rss_distill.adapters.repo_sqlite import SqliteRepository
from rss_distill.domain import NewArticle, Story
from rss_distill.ports import Repository
from tests.fakes import FakeRepository


class RepositoryContract:
    """Base contract every Repository implementation must satisfy."""

    @pytest.fixture
    def repo(self) -> Repository:
        raise NotImplementedError

    def test_upsert_feed_and_dedupe_article_insert(self, repo: Repository) -> None:
        now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        feed = repo.upsert_feed("https://example.com/rss", "Example", "Tech")
        assert len(repo.list_feeds()) == 1

        new_art = NewArticle(
            feed_id=feed.id,
            guid="g1",
            canonical_url="https://example.com/1",
            url_hash="hash1",
            title="Title 1",
            discovered_at=now,
        )
        inserted1 = repo.insert_articles([new_art])
        assert len(inserted1) == 1
        assert repo.is_article_known(feed.id, "g1", "hash1")

        inserted2 = repo.insert_articles([new_art])
        assert len(inserted2) == 0

    def test_run_and_issue_lifecycle(self, repo: Repository) -> None:
        now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        feed = repo.upsert_feed("https://example.com/rss", "Example", "Tech")
        [art] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="g1",
                    canonical_url="https://example.com/1",
                    url_hash="hash1",
                    title="Title 1",
                    discovered_at=now,
                )
            ]
        )
        run = repo.create_run("cli", now)
        story = Story(
            headline="Headline",
            category="Tech",
            tldr="TLDR",
            key_points=["Point 1"],
            primary_article_id=art.id,
            covered_article_ids=[art.id],
            kind="new",
        )
        with repo.transaction():
            issue = repo.create_issue(
                run_id=run.id,
                created_at=now,
                stories=[story],
                provider="fake",
                model="fake-model",
                prompt_version="v1",
                input_tokens=10,
                output_tokens=5,
            )
            repo.finish_run(
                run.id,
                finished_at=now,
                status="ok",
                feeds_ok=1,
                feeds_failed=0,
                new_articles=1,
                llm_input_tokens=10,
                error=None,
            )
        view = repo.get_issue(issue.id)
        assert view is not None
        assert len(view.stories) == 1
        assert len(repo.list_issues()) == 1
        repo.mark_issue_opened(issue.id, now)
        opened_view = repo.get_issue(issue.id)
        assert opened_view is not None
        assert opened_view.issue.opened_at == now

    def test_operational_queries_and_maintenance(self, repo: Repository) -> None:
        t0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        t1 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
        feed = repo.upsert_feed("https://example.com/rss", "Example", "Tech")
        [art] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="g-ops",
                    canonical_url="https://example.com/ops",
                    url_hash="hash-ops",
                    title="Ops Title",
                    discovered_at=t0,
                )
            ]
        )
        repo.update_article_extraction(
            art.id, extracted_text="Full body", extraction_method="bs4", attempts=1
        )
        repo.increment_article_attempts([art.id])
        pending = repo.list_pending_articles(10)
        assert pending[0].attempts == 2

        counts = repo.count_articles_by_status()
        assert counts.pending == 1

        stale_run = repo.create_run("manual", t0)
        assert repo.get_last_successful_run() is None
        assert repo.recover_stale_runs(t1) == 1
        runs = repo.list_runs(limit=5)
        assert runs[0].id == stale_run.id
        assert runs[0].status == "failed"

        pruned = repo.prune_article_text(t1)
        assert pruned == 1
        assert repo.is_article_known(feed.id, "g-ops", "hash-ops")
        assert repo.list_pending_articles(10)[0].extracted_text is None

    def test_save_get_and_prune_article_image(self, repo: Repository) -> None:
        t0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        t1 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
        feed = repo.upsert_feed("https://example.com/rss", "Example", "Tech")
        [art] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="g-img",
                    canonical_url="https://example.com/img",
                    url_hash="hash-img",
                    title="Img Title",
                    discovered_at=t0,
                )
            ]
        )
        assert repo.get_article_image(art.id) is None
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        repo.save_article_image(
            art.id,
            source_url="https://example.com/hero.png",
            content_type="image/png",
            data=png,
        )
        stored = repo.get_article_image(art.id)
        assert stored is not None
        assert stored.content_type == "image/png"
        assert stored.data == png
        assert stored.size_bytes == len(png)

        refreshed = repo.get_article(art.id)
        assert refreshed is not None
        assert refreshed.has_image is True
        assert refreshed.image_url == "https://example.com/hero.png"

        repo.prune_article_text(t1)
        assert repo.get_article_image(art.id) is None
        after_prune = repo.get_article(art.id)
        assert after_prune is not None
        assert after_prune.has_image is False

    def test_multi_images_per_article_ordering_and_bulk_counts(self, repo: Repository) -> None:
        t0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        feed = repo.upsert_feed("https://example.com/rss", "Example", "Tech")
        [art1, art2] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="g-m1",
                    canonical_url="https://example.com/m1",
                    url_hash="hash-m1",
                    title="Multi 1",
                    discovered_at=t0,
                ),
                NewArticle(
                    feed_id=feed.id,
                    guid="g-m2",
                    canonical_url="https://example.com/m2",
                    url_hash="hash-m2",
                    title="Multi 2",
                    discovered_at=t0,
                ),
            ]
        )
        b1 = b"\x89PNG\r\n\x1a\n" + b"\x01" * 16
        b2 = b"\x89PNG\r\n\x1a\n" + b"\x02" * 16
        id2 = repo.save_article_image(
            art1.id,
            source_url="https://example.com/second.png",
            content_type="image/png",
            data=b2,
            position=1,
            alt_text="Second",
            width=400,
            height=300,
            content_hash="h2",
            phash="0000000000000002",
        )
        id1 = repo.save_article_image(
            art1.id,
            source_url="https://example.com/first.png",
            content_type="image/png",
            data=b1,
            position=0,
            alt_text="First",
            width=800,
            height=600,
            content_hash="h1",
            phash="0000000000000001",
        )
        lead = repo.get_article_image(art1.id)
        assert lead is not None
        assert lead.id == id1
        assert lead.source_url == "https://example.com/first.png"

        by_id = repo.get_article_image_by_id(art1.id, id2)
        assert by_id is not None
        assert by_id.data == b2
        assert repo.get_article_image_by_id(art2.id, id2) is None

        metas = repo.list_article_images_meta(art1.id)
        assert [m.id for m in metas] == [id1, id2]
        assert [m.alt_text for m in metas] == ["First", "Second"]
        assert metas[0].width == 800
        assert metas[0].height == 600

        counts = repo.count_article_images_bulk([art1.id, art2.id])
        assert counts.get(art1.id) == 2
        assert counts.get(art2.id, 0) == 0

    def test_cached_icons_and_feed_icon_lifecycle(self, repo: Repository) -> None:
        t0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        t1 = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
        feed = repo.upsert_feed("https://example.com/rss", "Example", "Tech")
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        key1 = f"feed:{feed.id}:0123456789ab"
        key2 = f"feed:{feed.id}:fedcba987654"
        upload_key = "upload:0123456789abcdef"

        with repo.transaction():
            repo.save_cached_icon(
                key1,
                source_url="https://example.com/1.png",
                content_type="image/png",
                data=png,
                updated_at=t0,
            )
            repo.save_cached_icon(
                upload_key,
                source_url=None,
                content_type="image/webp",
                data=png,
                updated_at=t0,
            )
            repo.update_feed_icon(feed.id, icon_key=key1, checked_at=t0)

        assert key1 in repo.list_cached_icon_keys()
        assert upload_key in repo.list_cached_icon_keys()
        loaded = repo.get_cached_icon(key1)
        assert loaded is not None
        assert loaded.data == png

        # Updating feed icon cleans up superseded feed-scoped icon but keeps uploads
        with repo.transaction():
            repo.save_cached_icon(
                key2,
                source_url="https://example.com/2.png",
                content_type="image/png",
                data=png,
                updated_at=t1,
            )
            repo.update_feed_icon(feed.id, icon_key=key2, checked_at=t1)

        keys = repo.list_cached_icon_keys()
        assert key1 not in keys
        assert key2 in keys
        assert upload_key in keys
        assert repo.list_feeds()[0].icon_key == key2

        # Retention pruning does not remove cached icons
        repo.prune_article_text(t1)
        assert key2 in repo.list_cached_icon_keys()

        ok_run = repo.create_run("schedule", t1)
        with repo.transaction():
            repo.create_issue(
                run_id=ok_run.id,
                created_at=t1,
                stories=[],
                provider="fake",
                model="m1",
                prompt_version="v1",
                input_tokens=42,
                output_tokens=11,
            )
            repo.finish_run(
                ok_run.id,
                finished_at=t1,
                status="ok",
                feeds_ok=1,
                feeds_failed=0,
                new_articles=0,
                llm_input_tokens=42,
                error=None,
            )
        last_ok = repo.get_last_successful_run()
        assert last_ok is not None
        assert last_ok.id == ok_run.id
        usage = repo.get_token_usage_since(t1)
        assert len(usage) == 1
        assert usage[0].input_tokens == 42

    def test_accounts_and_request_id_filtering(self, repo: Repository) -> None:
        now = datetime(2026, 2, 1, 10, 0, tzinfo=UTC)
        default_acc = repo.get_account("default")
        assert default_acc is not None
        assert default_acc.id == 1

        work = repo.upsert_account("work", "Work Feed", now)
        assert work.slug == "work"
        assert work.display_name == "Work Feed"
        work_updated = repo.upsert_account("work", "Work News", now)
        assert work_updated.id == work.id
        assert work_updated.display_name == "Work News"
        assert repo.get_account("missing") is None
        assert [a.slug for a in repo.list_accounts()] == ["default", "work"]

        r_default = repo.create_run("cli", now, account_id=default_acc.id, request_id="req-1")
        r_work = repo.create_run("schedule", now, account_id=work.id, request_id="req-2")
        assert [r.id for r in repo.list_runs(account_id=work.id)] == [r_work.id]
        assert [r.id for r in repo.list_runs(request_id="req-1")] == [r_default.id]
        assert repo.list_runs(account_id=work.id, request_id="req-1") == []

        with repo.transaction():
            iss1 = repo.create_issue(
                run_id=r_default.id,
                created_at=now,
                stories=[],
                provider="fake",
                model="m1",
                prompt_version="v1",
                input_tokens=0,
                output_tokens=0,
                account_id=default_acc.id,
                request_id="req-1",
            )
            iss2 = repo.create_issue(
                run_id=r_work.id,
                created_at=now,
                stories=[],
                provider="fake",
                model="m1",
                prompt_version="v1",
                input_tokens=0,
                output_tokens=0,
                account_id=work.id,
                request_id="req-2",
            )

        assert [i.id for i in repo.list_issues(account_id=work.id)] == [iss2.id]
        assert [i.id for i in repo.list_issues(request_id="req-1")] == [iss1.id]
        assert [i.id for i in repo.list_issues(account_id=work.id, request_id="req-2")] == [iss2.id]
        assert repo.list_issues(account_id=default_acc.id, request_id="req-2") == []

    def test_article_range_queries_uuid_and_compression(self, repo: Repository) -> None:
        t1 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
        t2 = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
        feed = repo.upsert_feed("https://example.com/rss", "Example", "Tech")
        [a1, a2] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="g-r1",
                    canonical_url="https://example.com/r1",
                    url_hash="h-r1",
                    title="Old",
                    summary="RSS1",
                    published_at=t1,
                    discovered_at=t2,
                ),
                NewArticle(
                    feed_id=feed.id,
                    guid="g-r2",
                    canonical_url="https://example.com/r2",
                    url_hash="h-r2",
                    title="New",
                    summary="RSS2",
                    published_at=t2,
                    discovered_at=t2,
                ),
            ]
        )
        assert a1.uuid != ""
        assert a1.rss_text == "RSS1"
        assert repo.get_article(a1.id) is not None
        assert repo.get_article(999999) is None

        # Extraction must not alter published_at or discovered_at
        repo.update_article_extraction(
            a1.id, extracted_text="Body 1", extraction_method="bs4", attempts=1
        )
        refetched = repo.get_article(a1.id)
        assert refetched is not None
        assert refetched.published_at == t1
        assert refetched.discovered_at == t2
        assert refetched.extracted_text == "Body 1"

        # Range + unextracted/uncompressed filters
        in_window = repo.list_articles_in_range(from_ts=t2, to_ts=t2)
        assert [a.id for a in in_window] == [a2.id]
        unextracted = repo.list_articles_in_range(only_unextracted=True)
        assert [a.id for a in unextracted] == [a2.id]

        repo.update_article_compression(
            a1.id,
            compressed_text="Short 1",
            compressed_at=t2,
            provider="fake",
            model="fake-model",
        )
        uncompressed = repo.list_articles_in_range(only_uncompressed=True)
        assert [a.id for a in uncompressed] == [a2.id]
        counts = repo.count_articles_by_feed()
        assert counts[feed.id].total == 2
        assert counts[feed.id].extracted == 1
        assert counts[feed.id].unextracted == 1
        assert counts[feed.id].compressed == 1
        assert counts[feed.id].uncompressed == 1
        assert counts[feed.id].unread == 2
        assert counts[feed.id].read == 0

    def test_article_read_state_and_persisted_feed_stats(self, repo: Repository) -> None:
        t1 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
        t2 = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
        t_read = datetime(2026, 3, 3, 10, 0, tzinfo=UTC)
        f1 = repo.upsert_feed("https://example.com/rss1", "Feed 1", "Tech")
        f2 = repo.upsert_feed("https://example.com/rss2", "Feed 2", "Tech")
        [a1, a2] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=f1.id,
                    guid="g-f1-1",
                    canonical_url="https://example.com/f1/1",
                    url_hash="h-f1-1",
                    title="F1 A1",
                    published_at=t1,
                    discovered_at=t1,
                ),
                NewArticle(
                    feed_id=f1.id,
                    guid="g-f1-2",
                    canonical_url="https://example.com/f1/2",
                    url_hash="h-f1-2",
                    title="F1 A2",
                    published_at=t2,
                    discovered_at=t2,
                ),
            ]
        )
        [a3] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=f2.id,
                    guid="g-f2-1",
                    canonical_url="https://example.com/f2/1",
                    url_hash="h-f2-1",
                    title="F2 A1",
                    published_at=t2,
                    discovered_at=t2,
                )
            ]
        )
        assert repo.count_unread_articles() == 3

        repo.update_article_extraction(
            a1.id, extracted_text="Body", extraction_method="bs4", attempts=1
        )
        repo.update_article_compression(
            a1.id, compressed_text="TLDR", compressed_at=t2, provider="fake", model="m1"
        )
        updated_a1 = repo.set_article_read(a1.id, t_read)
        assert updated_a1 is not None
        assert updated_a1.read_at == t_read
        assert repo.set_article_read(999999, t_read) is None

        feeds_by_id = {f.id: f for f in repo.list_feeds()}
        assert feeds_by_id[f1.id].article_count == 2
        assert feeds_by_id[f1.id].read_count == 1
        assert feeds_by_id[f1.id].unread_count == 1
        assert feeds_by_id[f1.id].extracted_count == 1
        assert feeds_by_id[f1.id].unextracted_count == 1
        assert feeds_by_id[f1.id].compressed_count == 1
        assert feeds_by_id[f1.id].uncompressed_count == 1
        assert repo.count_unread_articles() == 2

        unread_only = repo.list_articles_in_range(only_unread=True)
        assert {a.id for a in unread_only} == {a2.id, a3.id}

        # read_since includes unread articles plus articles marked read at or after read_since
        t_earlier = t_read - timedelta(hours=2)
        t_later = t_read + timedelta(hours=1)
        assert {a.id for a in repo.list_articles_in_range(read_since=t_earlier)} == {
            a1.id,
            a2.id,
            a3.id,
        }
        assert {a.id for a in repo.list_articles_in_range(read_since=t_later)} == {a2.id, a3.id}

        # count_articles_by_feed respects only_unread and read_since
        unread_counts = repo.count_articles_by_feed(only_unread=True)
        assert unread_counts[f1.id].total == 1
        assert unread_counts[f1.id].unread == 1
        since_counts = repo.count_articles_by_feed(read_since=t_earlier)
        assert since_counts[f1.id].total == 2
        assert since_counts[f1.id].read == 1

        # Mark unread back to None
        reopened = repo.set_article_read(a1.id, None)
        assert reopened is not None
        assert reopened.read_at is None
        assert repo.count_unread_articles() == 3

        # Bulk mark_articles_read per feed
        marked_f1 = repo.mark_articles_read(t_read, feed_id=f1.id)
        assert marked_f1 == 2
        assert repo.count_unread_articles() == 1
        assert repo.mark_articles_read(t_read, feed_id=f1.id) == 0

        # Bulk mark_articles_read globally
        marked_rest = repo.mark_articles_read(t_read)
        assert marked_rest == 1
        assert repo.count_unread_articles() == 0

    def test_blocked_articles_hidden_from_listing_and_stats_but_remembered(
        self, repo: Repository
    ) -> None:
        now = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
        feed = repo.upsert_feed("https://example.com/blocked.xml", "BlockedFeed", "Tech")
        [visible, blocked] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="g-vis",
                    canonical_url="https://example.com/vis",
                    url_hash="h-vis",
                    title="Visible",
                    discovered_at=now,
                    status="pending",
                ),
                NewArticle(
                    feed_id=feed.id,
                    guid="g-blk",
                    canonical_url="https://example.com/blk",
                    url_hash="h-blk",
                    title="Sponsored: Hidden",
                    discovered_at=now,
                    status="ignored",
                    ignore_reason="blocked",
                ),
            ]
        )
        assert repo.is_article_known(feed.id, blocked.guid, blocked.url_hash) is True
        listed = repo.list_articles_in_range(feed_id=feed.id)
        assert [a.id for a in listed] == [visible.id]
        feeds_by_id = {f.id: f for f in repo.list_feeds()}
        assert feeds_by_id[feed.id].article_count == 1
        assert feeds_by_id[feed.id].unread_count == 1
        assert repo.count_unread_articles() == 1
        counts = repo.count_articles_by_feed()
        assert counts[feed.id].total == 1
        assert counts[feed.id].unread == 1

    def test_delete_old_articles_preserves_issue_linked_and_refreshes_stats(
        self, repo: Repository
    ) -> None:
        old_ts = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
        new_ts = datetime(2026, 4, 1, 10, 0, tzinfo=UTC)
        cutoff = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
        feed = repo.upsert_feed("https://example.com/ret.xml", "RetFeed", "Tech")
        [old_free, old_linked, recent] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="g-old-free",
                    canonical_url="https://example.com/old-free",
                    url_hash="h-old-free",
                    title="Old Free",
                    discovered_at=old_ts,
                ),
                NewArticle(
                    feed_id=feed.id,
                    guid="g-old-linked",
                    canonical_url="https://example.com/old-linked",
                    url_hash="h-old-linked",
                    title="Old Linked",
                    discovered_at=old_ts,
                ),
                NewArticle(
                    feed_id=feed.id,
                    guid="g-recent",
                    canonical_url="https://example.com/recent",
                    url_hash="h-recent",
                    title="Recent",
                    discovered_at=new_ts,
                ),
            ]
        )
        repo.save_article_image(
            old_free.id,
            source_url="https://example.com/img.png",
            content_type="image/png",
            data=b"png",
        )
        run = repo.create_run("cli", old_ts)
        repo.create_issue(
            run_id=run.id,
            created_at=old_ts,
            stories=[
                Story(
                    headline="Linked",
                    category="Tech",
                    tldr="TLDR",
                    key_points=["p1"],
                    primary_article_id=old_linked.id,
                    covered_article_ids=[old_linked.id],
                    kind="new",
                )
            ],
            provider="fake",
            model="m1",
            prompt_version="v1",
            input_tokens=0,
            output_tokens=0,
        )

        deleted = repo.delete_old_articles(cutoff)
        assert deleted == 1
        assert repo.get_article(old_free.id) is None
        assert repo.get_article_image(old_free.id) is None
        assert repo.get_article(old_linked.id) is not None
        assert repo.get_article(recent.id) is not None
        feeds_by_id = {f.id: f for f in repo.list_feeds()}
        assert feeds_by_id[feed.id].article_count == 2

    def test_save_unsave_and_retention_protection(self, repo: Repository) -> None:
        old_ts = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
        save_ts_1 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
        save_ts_2 = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
        cutoff = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
        feed = repo.upsert_feed("https://example.com/saved.xml", "SavedFeed", "Tech")
        [a1, a2] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="g-s1",
                    canonical_url="https://example.com/s1",
                    url_hash="h-s1",
                    title="Saved 1",
                    discovered_at=old_ts,
                ),
                NewArticle(
                    feed_id=feed.id,
                    guid="g-s2",
                    canonical_url="https://example.com/s2",
                    url_hash="h-s2",
                    title="Saved 2",
                    discovered_at=old_ts,
                ),
            ]
        )
        repo.update_article_extraction(
            a1.id, extracted_text="Kept body", extraction_method="bs4", attempts=1
        )
        repo.save_article_image(
            a1.id,
            source_url="https://example.com/s1.png",
            content_type="image/png",
            data=b"png",
        )
        assert repo.set_article_saved(999999, save_ts_1) is None
        s1 = repo.set_article_saved(a1.id, save_ts_1)
        s2 = repo.set_article_saved(a2.id, save_ts_2)
        assert s1 is not None and s1.saved_at == save_ts_1
        assert s2 is not None and s2.saved_at == save_ts_2
        assert repo.count_saved_articles() == 2

        saved_list = repo.list_articles_in_range(only_saved=True)
        assert [a.id for a in saved_list] == [a1.id, a2.id]

        # Retention cleanup must ignore saved articles (text, image, and row)
        assert repo.prune_article_text(cutoff) == 0
        assert repo.delete_old_articles(cutoff) == 0
        still_s1 = repo.get_article(a1.id)
        assert still_s1 is not None
        assert still_s1.extracted_text == "Kept body"
        assert still_s1.has_image is True
        assert repo.get_article_image(a1.id) is not None

        # Unsaving makes the article eligible for cleanup again
        unsaved = repo.set_article_saved(a1.id, None)
        assert unsaved is not None and unsaved.saved_at is None
        assert repo.count_saved_articles() == 1
        assert repo.prune_article_text(cutoff) == 1
        assert repo.delete_old_articles(cutoff) == 1
        assert repo.get_article(a1.id) is None
        assert repo.get_article(a2.id) is not None

    def test_list_articles_in_range_sort_order(self, repo: Repository) -> None:
        t1 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
        t2 = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
        t3 = datetime(2026, 3, 3, 10, 0, tzinfo=UTC)
        feed = repo.upsert_feed("https://example.com/sort-rss", "Sort Feed", "Tech")
        [a1, a2, a3] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="g1",
                    canonical_url="https://example.com/sort-1",
                    url_hash="sort-h1",
                    uuid="sort-u1",
                    title="Oldest",
                    published_at=t1,
                    discovered_at=t3,
                    status="pending",
                ),
                NewArticle(
                    feed_id=feed.id,
                    guid="g2",
                    canonical_url="https://example.com/sort-2",
                    url_hash="sort-h2",
                    uuid="sort-u2",
                    title="Middle",
                    published_at=None,
                    discovered_at=t2,
                    status="pending",
                ),
                NewArticle(
                    feed_id=feed.id,
                    guid="g3",
                    canonical_url="https://example.com/sort-3",
                    url_hash="sort-h3",
                    uuid="sort-u3",
                    title="Newest",
                    published_at=t3,
                    discovered_at=t1,
                    status="pending",
                ),
            ]
        )

        assert [a.id for a in repo.list_articles_in_range()] == [a1.id, a2.id, a3.id]
        assert [a.id for a in repo.list_articles_in_range(sort_order="newest")] == [
            a3.id,
            a2.id,
            a1.id,
        ]
        assert [a.id for a in repo.list_articles_in_range(sort_order="oldest")] == [
            a1.id,
            a2.id,
            a3.id,
        ]

        repo.set_article_saved(a1.id, t3)
        repo.set_article_saved(a3.id, t1)
        assert [
            a.id for a in repo.list_articles_in_range(only_saved=True, sort_order="newest")
        ] == [
            a1.id,
            a3.id,
        ]
        assert [
            a.id for a in repo.list_articles_in_range(only_saved=True, sort_order="oldest")
        ] == [
            a3.id,
            a1.id,
        ]

    def test_feed_ids_filtering_and_saved_counts_by_feed(self, repo: Repository) -> None:
        now = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
        f1 = repo.upsert_feed("https://example.com/tech1", "Tech One", "Tech")
        f2 = repo.upsert_feed("https://example.com/tech2", "Tech Two", "Tech")
        f3 = repo.upsert_feed("https://example.com/news1", "News One", "News")
        [a1, a2, a3] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=f1.id,
                    guid="fg1",
                    canonical_url="https://example.com/f1",
                    url_hash="fh1",
                    title="F1",
                    discovered_at=now,
                ),
                NewArticle(
                    feed_id=f2.id,
                    guid="fg2",
                    canonical_url="https://example.com/f2",
                    url_hash="fh2",
                    title="F2",
                    discovered_at=now + timedelta(minutes=1),
                ),
                NewArticle(
                    feed_id=f3.id,
                    guid="fg3",
                    canonical_url="https://example.com/f3",
                    url_hash="fh3",
                    title="F3",
                    discovered_at=now + timedelta(minutes=2),
                ),
            ]
        )
        assert [a.id for a in repo.list_articles_in_range(feed_ids=[f1.id, f2.id])] == [
            a1.id,
            a2.id,
        ]
        assert repo.list_articles_in_range(feed_ids=[]) == []

        repo.set_article_saved(a1.id, now)
        repo.set_article_saved(a3.id, now)
        assert repo.count_saved_articles_by_feed() == {f1.id: 1, f3.id: 1}
        assert [a.id for a in repo.list_articles_in_range(only_saved=True, feed_id=f1.id)] == [
            a1.id
        ]

        updated = repo.mark_articles_read(now, feed_ids=[f1.id, f2.id])
        assert updated == 2
        assert repo.mark_articles_read(now, feed_ids=[]) == 0
        assert [a.id for a in repo.list_articles_in_range(only_unread=True)] == [a3.id]

    def test_auth_users_sessions_invites_and_per_user_article_states(
        self, repo: Repository
    ) -> None:
        now = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
        with repo.transaction():
            u1 = repo.create_auth_user(
                email="admin@example.com",
                password_hash="hash1",  # noqa: S106
                role="admin",
                created_at=now,
                display_name="Admin",
                must_change_password=True,
            )
            u2 = repo.create_auth_user(
                email="user@example.com",
                password_hash="hash2",  # noqa: S106
                role="user",
                created_at=now,
            )
        assert repo.get_primary_auth_user() is not None
        assert repo.get_auth_user_by_email("ADMIN@EXAMPLE.COM") is not None
        assert len(repo.list_auth_users()) == 2

        with repo.transaction():
            repo.update_auth_user_credentials(
                u1.id,
                email="boss@example.com",
                must_change_password=False,
                updated_at=now,
            )
            repo.update_auth_user_admin_fields(u2.id, role="admin", is_active=False, updated_at=now)
            repo.update_auth_user_totp(
                u1.id,
                totp_secret_enc="enc",  # noqa: S106
                totp_enabled=True,
                last_totp_step=10,
                updated_at=now,
            )
            repo.record_totp_step(u1.id, 11, now)
            repo.record_auth_failure(
                u1.id, failed_attempts=5, locked_until=now + timedelta(minutes=1), updated_at=now
            )
            repo.reset_auth_failures(u1.id, now)

            s1 = repo.create_session(
                user_id=u1.id,
                token_hash="tok1",  # noqa: S106
                remember_me=True,
                user_agent="ua",
                ip_address="127.0.0.1",
                created_at=now,
                expires_at=now + timedelta(days=30),
            )
            s2 = repo.create_session(
                user_id=u1.id,
                token_hash="tok2",  # noqa: S106
                remember_me=True,
                user_agent="ua2",
                ip_address="127.0.0.2",
                created_at=now,
                expires_at=now + timedelta(days=30),
            )
            repo.touch_session(
                s1.id, last_seen_at=now + timedelta(hours=2), expires_at=now + timedelta(days=31)
            )
            assert repo.get_session_by_token_hash("tok1") is not None
            assert len(repo.list_sessions(u1.id)) == 2
            assert repo.delete_session(s2.id, u1.id) is True
            assert repo.delete_other_sessions(u1.id, s1.id) == 0
            repo.delete_session_by_token_hash("tok1")
            assert repo.delete_all_sessions(u1.id) == 0

            repo.create_mfa_challenge(
                token_hash="mfa1",  # noqa: S106
                user_id=u1.id,
                remember_me=True,
                expires_at=now + timedelta(minutes=5),
            )
            assert repo.consume_mfa_challenge("mfa1", now) is not None
            repo.delete_mfa_challenge("mfa1")
            assert repo.consume_mfa_challenge("mfa1", now) is None
            repo.create_mfa_challenge(
                token_hash="mfa_exp",  # noqa: S106
                user_id=u1.id,
                remember_me=False,
                expires_at=now - timedelta(minutes=1),
            )
            assert repo.consume_mfa_challenge("mfa_exp", now) is None
            assert repo.delete_session(999999, u1.id) is False
            assert repo.delete_invite(999999) is False
            assert repo.get_article(999999, user_id=u1.id) is None
            assert repo.set_article_read(999999, now, user_id=u1.id) is None
            assert repo.set_article_saved(999999, now, user_id=u1.id) is None

            repo.replace_recovery_codes(u1.id, ["h1", "h2"])
            unused = repo.list_unused_recovery_codes(u1.id)
            assert len(unused) == 2
            repo.mark_recovery_code_used(unused[0].id, now)
            assert len(repo.list_unused_recovery_codes(u1.id)) == 1

            inv = repo.create_invite(
                token_hash="inv1",  # noqa: S106
                email="new@example.com",
                role="user",
                created_by_user_id=u1.id,
                created_at=now,
                expires_at=now + timedelta(hours=24),
            )
            assert repo.get_invite_by_token_hash("inv1") is not None
            assert len(repo.list_pending_invites(now)) == 1
            repo.mark_invite_used(inv.id, now)
            assert repo.list_pending_invites(now) == []
            assert repo.delete_invite(inv.id) is True

            repo.prune_expired_auth_records(now + timedelta(days=60))

        feed = repo.upsert_feed("https://example.com/u.xml", "U", "Tech")
        with repo.transaction():
            art = repo.insert_articles(
                [
                    NewArticle(
                        feed_id=feed.id,
                        guid="ua1",
                        canonical_url="https://example.com/ua1",
                        url_hash="uah1",
                        title="Per-user story",
                        summary="s",
                        published_at=now,
                        discovered_at=now,
                        status="delivered",
                    )
                ]
            )[0]
            repo.set_article_read(art.id, now, user_id=u1.id)
            repo.set_article_saved(art.id, now, user_id=u1.id)
        assert repo.count_unread_articles(user_id=u1.id) == 0
        assert repo.count_unread_articles(user_id=u2.id) == 1
        assert repo.count_saved_articles(user_id=u1.id) == 1
        assert repo.count_saved_articles(user_id=u2.id) == 0
        assert repo.count_saved_articles_by_feed(user_id=u1.id) == {feed.id: 1}
        assert repo.get_article(art.id, user_id=u1.id) is not None
        assert len(repo.list_articles_in_range(user_id=u1.id, only_saved=True)) == 1
        assert len(repo.list_articles_in_range(user_id=u2.id, only_unread=True)) == 1
        assert (
            len(
                repo.list_articles_in_range(
                    user_id=u1.id,
                    from_ts=now - timedelta(hours=1),
                    to_ts=now + timedelta(hours=1),
                    feed_id=feed.id,
                    only_unextracted=True,
                    only_uncompressed=True,
                    read_since=now - timedelta(hours=1),
                    include_ignored=False,
                    sort_order="newest",
                )
            )
            == 1
        )
        assert (
            len(
                repo.list_articles_in_range(
                    user_id=u2.id,
                    feed_ids=[feed.id],
                )
            )
            == 1
        )
        assert repo.count_articles_by_feed(user_id=u1.id, only_unread=True) == {}
        assert (
            repo.count_articles_by_feed(
                user_id=u2.id,
                from_ts=now - timedelta(hours=1),
                to_ts=now + timedelta(hours=1),
                read_since=now - timedelta(hours=1),
                include_ignored=False,
            )[feed.id].unread
            == 1
        )
        assert (
            repo.mark_articles_read(
                now,
                feed_id=feed.id,
                from_ts=now - timedelta(hours=1),
                to_ts=now + timedelta(hours=1),
                user_id=u2.id,
            )
            == 1
        )
        assert repo.set_article_read(art.id, None, user_id=u2.id) is not None
        assert repo.set_article_saved(art.id, None, user_id=u1.id) is not None
        assert repo.count_unread_articles(user_id=u2.id) == 1

    def test_passkeys_webauthn_challenges_and_mfa_attempts(self, repo: Repository) -> None:
        now = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
        with repo.transaction():
            u1 = repo.create_auth_user(
                email="pk1@example.com",
                password_hash="h1",  # noqa: S106
                role="admin",
                created_at=now,
            )
            u2 = repo.create_auth_user(
                email="pk2@example.com",
                password_hash="h2",  # noqa: S106
                role="user",
                created_at=now,
            )
            pk1 = repo.create_passkey(
                user_id=u1.id,
                credential_id="cred-a",
                public_key=b"\x01\x02\x03",
                sign_count=1,
                transports=["internal", "hybrid"],
                aaguid="0000-1111",
                label="MacBook",
                created_at=now,
            )
            pk2 = repo.create_passkey(
                user_id=u1.id,
                credential_id="cred-b",
                public_key=b"\x04\x05",
                sign_count=0,
                transports=[],
                aaguid="",
                label="YubiKey",
                created_at=now + timedelta(minutes=1),
            )
        assert repo.count_passkeys(u1.id) == 2
        assert repo.count_passkeys(u2.id) == 0
        assert [p.credential_id for p in repo.list_passkeys(u1.id)] == ["cred-b", "cred-a"]
        found = repo.get_passkey_by_credential_id("cred-a")
        assert found is not None and found.public_key == b"\x01\x02\x03"
        assert found.transports == ["internal", "hybrid"]
        assert repo.get_passkey_by_credential_id("missing") is None

        with repo.transaction():
            repo.update_passkey_usage(pk1.id, sign_count=5, last_used_at=now + timedelta(hours=1))
        updated = repo.get_passkey_by_credential_id("cred-a")
        assert updated is not None
        assert updated.sign_count == 5
        assert updated.last_used_at == now + timedelta(hours=1)

        with repo.transaction():
            assert repo.delete_passkey(pk1.id, u2.id) is False
            assert repo.delete_passkey(pk1.id, u1.id) is True
            assert repo.count_passkeys(u1.id) == 1
            assert repo.delete_all_passkeys(u1.id) == 1
            assert repo.count_passkeys(u1.id) == 0
            assert repo.delete_passkey(pk2.id, u1.id) is False

        with repo.transaction():
            repo.create_webauthn_challenge(
                token_hash="wch1",  # noqa: S106
                user_id=u1.id,
                purpose="register",
                challenge_b64="Y2hhbGxlbmdl",
                remember_me=True,
                expires_at=now + timedelta(minutes=5),
            )
            assert repo.pop_webauthn_challenge("wch1", purpose="authenticate", now=now) is None
            popped = repo.pop_webauthn_challenge("wch1", purpose="register", now=now)
            assert popped is not None and popped.challenge_b64 == "Y2hhbGxlbmdl"
            assert repo.pop_webauthn_challenge("wch1", purpose="register", now=now) is None

            repo.create_webauthn_challenge(
                token_hash="wch_exp",  # noqa: S106
                user_id=None,
                purpose="authenticate",
                challenge_b64="ZXhw",
                remember_me=False,
                expires_at=now - timedelta(seconds=1),
            )
            assert repo.pop_webauthn_challenge("wch_exp", purpose="authenticate", now=now) is None

            repo.create_mfa_challenge(
                token_hash="mfa_att",  # noqa: S106
                user_id=u1.id,
                remember_me=True,
                expires_at=now + timedelta(minutes=5),
            )
            assert repo.increment_mfa_challenge_attempts("mfa_att") == 1
            assert repo.increment_mfa_challenge_attempts("mfa_att") == 2
            assert repo.increment_mfa_challenge_attempts("missing_mfa") == 0
            mfa = repo.consume_mfa_challenge("mfa_att", now)
            assert mfa is not None and mfa.attempts == 2

            repo.create_webauthn_challenge(
                token_hash="wch_prune",  # noqa: S106
                user_id=None,
                purpose="authenticate",
                challenge_b64="cHJ1bmU",
                remember_me=False,
                expires_at=now - timedelta(minutes=1),
            )
            inv_used = repo.create_invite(
                token_hash="inv_used",  # noqa: S106
                email="used@example.com",
                role="user",
                created_by_user_id=u1.id,
                created_at=now,
                expires_at=now + timedelta(hours=24),
            )
            repo.mark_invite_used(inv_used.id, now)
            pruned = repo.prune_expired_auth_records(now)
            assert pruned >= 2
            assert repo.get_invite_by_token_hash("inv_used") is None

    def test_user_preferences_and_llm_daily_usage(self, repo: Repository) -> None:
        now = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
        with repo.transaction():
            user = repo.create_auth_user(
                email="prefs@example.com",
                password_hash="h",  # noqa: S106
                role="user",
                created_at=now,
            )
        assert repo.get_user_preferences(user.id) is None

        with repo.transaction():
            prefs1 = repo.upsert_user_preferences(
                user.id,
                show_article_preview=True,
                auto_mark_read_mode="timer",
                auto_mark_read_delay_seconds=5,
                mobile_after_mark_read="next_article",
                share_button_action="copy",
                updated_at=now,
            )
            assert prefs1.show_article_preview is True
            assert prefs1.auto_mark_read_mode == "timer"
            assert prefs1.auto_mark_read_delay_seconds == 5
            assert prefs1.mobile_after_mark_read == "next_article"
            assert prefs1.share_button_action == "copy"

            prefs2 = repo.upsert_user_preferences(
                user.id,
                show_article_preview=False,
                auto_mark_read_mode="off",
                auto_mark_read_delay_seconds=10,
                mobile_after_mark_read="back_to_list",
                share_button_action="share",
                updated_at=now + timedelta(minutes=1),
            )
            assert prefs2.show_article_preview is False
            assert prefs2.auto_mark_read_mode == "off"
            assert prefs2.share_button_action == "share"
            loaded = repo.get_user_preferences(user.id)
            assert loaded == prefs2

        assert repo.get_daily_input_tokens("2026-03-01") == 0
        with repo.transaction():
            t1 = repo.add_daily_token_usage(
                "2026-03-01", input_tokens=150, output_tokens=30, updated_at=now
            )
            t2 = repo.add_daily_token_usage(
                "2026-03-01", input_tokens=50, output_tokens=10, updated_at=now
            )
            t3 = repo.add_daily_token_usage(
                "2026-03-01", input_tokens=-25, output_tokens=-5, updated_at=now
            )
        assert t1 == 150
        assert t2 == 200
        assert t3 == 200
        assert repo.get_daily_input_tokens("2026-03-01") == 200
        assert repo.get_daily_input_tokens("2026-03-02") == 0


class TestFakeRepository(RepositoryContract):
    @pytest.fixture
    def repo(self) -> Repository:
        return FakeRepository()


class TestSqliteRepository(RepositoryContract):
    @pytest.fixture
    def repo(self, tmp_path: Path) -> Iterator[Repository]:
        repository = SqliteRepository(tmp_path / "test.db")
        yield repository
        repository.close()
