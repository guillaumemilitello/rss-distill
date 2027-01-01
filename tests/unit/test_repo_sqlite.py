"""Unit tests for SqliteRepository migrations, rollback, and status transitions."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rss_distill.adapters.repo_sqlite import SqliteRepository
from rss_distill.domain import NewArticle


def test_migrations_are_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "app.db"
    repo1 = SqliteRepository(db_path)
    repo1.upsert_feed("https://example.com/rss", "Example", "Tech")
    repo1.close()

    repo2 = SqliteRepository(db_path)
    feeds = repo2.list_feeds()
    assert len(feeds) == 1
    assert feeds[0].name == "Example"
    repo2.close()


def test_transaction_rollback_on_error(tmp_path: Path) -> None:
    repo = SqliteRepository(tmp_path / "app.db")
    with pytest.raises(RuntimeError, match="boom"), repo.transaction():
        repo.upsert_feed("https://example.com/rss", "Example", "Tech")
        raise RuntimeError("boom")
    assert repo.list_feeds() == []
    repo.close()


def test_article_status_transitions_and_queries(tmp_path: Path) -> None:
    repo = SqliteRepository(tmp_path / "app.db")
    now = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    feed = repo.upsert_feed("https://example.com/rss", "Example", "Tech")
    repo.update_feed_fetch(
        feed.id,
        etag='"abc"',
        last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
        bootstrapped=True,
        consecutive_failures=0,
        last_error=None,
        last_checked_at=now,
    )
    updated_feed = repo.list_feeds()[0]
    assert updated_feed.bootstrapped is True
    assert updated_feed.etag == '"abc"'

    [a1, a2] = repo.insert_articles(
        [
            NewArticle(
                feed_id=feed.id,
                guid="g1",
                canonical_url="https://example.com/1",
                url_hash="h1",
                title="One",
                discovered_at=now,
            ),
            NewArticle(
                feed_id=feed.id,
                guid="g2",
                canonical_url="https://example.com/2",
                url_hash="h2",
                title="Two",
                discovered_at=now - timedelta(hours=1),
            ),
        ]
    )
    repo.update_article_extraction(
        a1.id, extracted_text="Full text", extraction_method="bs4", attempts=1
    )
    pending = repo.list_pending_articles(limit=10)
    assert [a.id for a in pending] == [a1.id, a2.id]
    assert pending[0].extracted_text == "Full text"

    repo.mark_articles_ignored([a2.id], "repeat")
    pending_after = repo.list_pending_articles(limit=10)
    assert [a.id for a in pending_after] == [a1.id]
    assert repo.list_recent_delivered_articles(now - timedelta(hours=24)) == []
    repo.close()


def test_prune_old_issues_keeps_article_memory(tmp_path: Path) -> None:
    repo = SqliteRepository(tmp_path / "app.db")
    now = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
    feed = repo.upsert_feed("https://example.com/rss", "Example", "Tech")
    run = repo.create_run("cli", now)
    for i in range(1, 4):
        [art] = repo.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid=f"g{i}",
                    canonical_url=f"https://example.com/{i}",
                    url_hash=f"h{i}",
                    title=f"Title {i}",
                    discovered_at=now + timedelta(minutes=i),
                )
            ]
        )
        repo.create_issue(
            run_id=run.id,
            created_at=now + timedelta(minutes=i),
            stories=[],
            provider="fake",
            model="fake",
            prompt_version="v1",
            input_tokens=0,
            output_tokens=0,
        )
        assert repo.is_article_known(feed.id, art.guid, art.url_hash)

    pruned = repo.prune_old_issues(keep_latest=2)
    assert pruned == 1
    assert len(repo.list_issues()) == 2
    assert repo.is_article_known(feed.id, "g1", "h1")
    repo.close()


def test_migration_0003_seeds_default_account_and_sets_busy_timeout(tmp_path: Path) -> None:
    repo = SqliteRepository(tmp_path / "app.db")
    timeout = int(repo._conn.execute("PRAGMA busy_timeout;").fetchone()[0])
    assert timeout == 15000
    version = int(repo._conn.execute("PRAGMA user_version;").fetchone()[0])
    assert version >= 3
    default_acc = repo.get_account("default")
    assert default_acc is not None
    assert default_acc.id == 1
    repo.close()


def test_migration_0003_upgrades_populated_v2_database(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "legacy.db"
    mig_dir = Path("src/rss_distill/adapters/migrations")
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript((mig_dir / "0001_init.sql").read_text(encoding="utf-8"))
    conn.executescript((mig_dir / "0002_article_rss_content.sql").read_text(encoding="utf-8"))
    conn.execute("PRAGMA user_version = 2;")
    conn.execute(
        "INSERT INTO runs (trigger, started_at, status) "
        "VALUES ('cli', '2026-01-01T00:00:00+00:00', 'ok')"
    )
    conn.execute(
        "INSERT INTO issues (run_id, created_at, story_count, provider, model, prompt_version, "
        "input_tokens, output_tokens) "
        "VALUES (1, '2026-01-01T00:00:00+00:00', 0, 'fake', 'm', 'v1', 0, 0)"
    )
    conn.commit()
    conn.close()

    repo = SqliteRepository(db_path)
    runs = repo.list_runs()
    issues = repo.list_issues()
    assert len(runs) == 1
    assert runs[0].account_id == 1
    assert runs[0].request_id is None
    assert len(issues) == 1
    assert issues[0].account_id == 1
    assert issues[0].request_id is None
    repo.close()


def test_migration_0009_adds_saved_at_column(tmp_path: Path) -> None:
    repo = SqliteRepository(tmp_path / "app.db")
    version = int(repo._conn.execute("PRAGMA user_version;").fetchone()[0])
    assert version >= 9
    cols = {str(r["name"]) for r in repo._conn.execute("PRAGMA table_info(articles);").fetchall()}
    assert "saved_at" in cols
    repo.close()


def test_migration_0014_adds_share_button_action_column(tmp_path: Path) -> None:
    repo = SqliteRepository(tmp_path / "app.db")
    version = int(repo._conn.execute("PRAGMA user_version;").fetchone()[0])
    assert version >= 14
    cols = {
        str(r["name"])
        for r in repo._conn.execute("PRAGMA table_info(user_preferences);").fetchall()
    }
    assert "share_button_action" in cols
    repo.close()


def test_migration_0015_renames_compress_columns_preserving_data(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "v14.db"
    mig_dir = Path("src/rss_distill/adapters/migrations")
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys=ON;")
    for mig in sorted(mig_dir.glob("*.sql")):
        ver = int(mig.stem.split("_", 1)[0])
        if ver <= 14:
            conn.executescript(mig.read_text(encoding="utf-8"))
    conn.execute("PRAGMA user_version = 14;")
    conn.execute(
        "INSERT INTO feeds (url, name, category, compressed_count, uncompressed_count) "
        "VALUES ('https://example.com/rss', 'Ex', 'Tech', 1, 0)"
    )
    conn.execute(
        "INSERT INTO articles (feed_id, guid, canonical_url, url_hash, uuid, title, "
        "discovered_at, compressed_text, compressed_at, compression_provider, "
        "compression_model, compression_input_tokens, compression_output_tokens) "
        "VALUES (1, 'g1', 'https://example.com/1', 'h1', 'u1', 'Hello', "
        '\'2026-12-01T00:00:00+00:00\', \'{"tldr":"Short","body":""}\', '
        "'2026-12-01T01:00:00+00:00', 'gemini', 'gemini-test', 120, 45)"
    )
    conn.commit()
    conn.close()

    repo = SqliteRepository(db_path)
    version = int(repo._conn.execute("PRAGMA user_version;").fetchone()[0])
    assert version >= 15
    art_cols = {
        str(r["name"]) for r in repo._conn.execute("PRAGMA table_info(articles);").fetchall()
    }
    feed_cols = {str(r["name"]) for r in repo._conn.execute("PRAGMA table_info(feeds);").fetchall()}
    assert {
        "distilled_text",
        "distilled_at",
        "distill_provider",
        "distill_model",
        "distill_input_tokens",
        "distill_output_tokens",
    }.issubset(art_cols)
    assert {"distilled_count", "undistilled_count"}.issubset(feed_cols)
    assert "compressed_text" not in art_cols
    assert "compressed_count" not in feed_cols

    art = repo.get_article(1)
    assert art is not None
    assert art.distilled_text == '{"tldr":"Short","body":""}'
    assert art.distill_provider == "gemini"
    assert art.distill_model == "gemini-test"
    assert art.distill_input_tokens == 120
    assert art.distill_output_tokens == 45
    feeds = repo.list_feeds()
    assert feeds[0].distilled_count == 1
    assert feeds[0].undistilled_count == 0
    repo.close()
