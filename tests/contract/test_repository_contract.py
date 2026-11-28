"""Contract tests for the Repository port."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from less_news.adapters.repo_sqlite import SqliteRepository
from less_news.domain import NewArticle, Story
from less_news.ports import Repository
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
            art.id, text="Full body", extraction_method="bs4", attempts=1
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
        assert repo.list_pending_articles(10)[0].text is None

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
