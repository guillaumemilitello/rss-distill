"""SQLite Repository adapter with schema migrations."""

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from rss_distill.core.canonical import article_uuid
from rss_distill.domain import (
    Account,
    Article,
    ArticleCounts,
    ArticleImage,
    ArticleImageMeta,
    ArticleSortOrder,
    ArticleStatus,
    AuthInvite,
    AuthMfaChallenge,
    AuthPasskey,
    AuthRecoveryCode,
    AuthSession,
    AuthUser,
    AuthWebAuthnChallenge,
    AutoMarkReadMode,
    CachedIcon,
    ClusterKind,
    Feed,
    FeedArticleCounts,
    IgnoreReason,
    Issue,
    IssueView,
    MobileAfterMarkRead,
    ModelTokenUsage,
    NewArticle,
    Run,
    RunStatus,
    RunTrigger,
    ShareButtonAction,
    Story,
    UserPreferences,
    UserRole,
)
from rss_distill.ports import RepositoryError

_MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def _parse_dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value)


def _row_to_feed(row: sqlite3.Row) -> Feed:
    return Feed(
        id=int(row["id"]),
        url=str(row["url"]),
        name=str(row["name"]),
        category=str(row["category"]),
        etag=row["etag"],
        last_modified=row["last_modified"],
        bootstrapped=bool(row["bootstrapped"]),
        consecutive_failures=int(row["consecutive_failures"]),
        last_error=row["last_error"],
        last_checked_at=_parse_dt(row["last_checked_at"]),
        icon_key=row["icon_key"],
        icon_checked_at=_parse_dt(row["icon_checked_at"]),
        article_count=int(row["article_count"] or 0),
        read_count=int(row["read_count"] or 0),
        unread_count=int(row["unread_count"] or 0),
        extracted_count=int(row["extracted_count"] or 0),
        unextracted_count=int(row["unextracted_count"] or 0),
        compressed_count=int(row["compressed_count"] or 0),
        uncompressed_count=int(row["uncompressed_count"] or 0),
    )


def _row_to_article(row: sqlite3.Row) -> Article:
    return Article(
        id=int(row["id"]),
        feed_id=int(row["feed_id"]),
        guid=str(row["guid"]),
        canonical_url=str(row["canonical_url"]),
        url_hash=str(row["url_hash"]),
        uuid=str(row["uuid"]),
        title=str(row["title"]),
        summary=str(row["summary"]),
        rss_content=str(row["rss_content"]),
        rss_text=str(row["rss_text"]),
        image_url=row["image_url"],
        has_image=bool(row["has_image"]),
        extracted_text=row["extracted_text"],
        extraction_method=row["extraction_method"],
        compressed_text=row["compressed_text"],
        compressed_at=_parse_dt(row["compressed_at"]),
        compression_provider=row["compression_provider"],
        compression_model=row["compression_model"],
        compression_input_tokens=int(row["compression_input_tokens"] or 0),
        compression_output_tokens=int(row["compression_output_tokens"] or 0),
        published_at=_parse_dt(row["published_at"]),
        discovered_at=datetime.fromisoformat(str(row["discovered_at"])),
        read_at=_parse_dt(row["read_at"]),
        saved_at=_parse_dt(row["saved_at"]),
        status=cast(ArticleStatus, row["status"]),
        ignore_reason=cast(IgnoreReason | None, row["ignore_reason"]),
        attempts=int(row["attempts"]),
        issue_id=row["issue_id"],
        story_id=row["story_id"],
    )


def _row_to_account(row: sqlite3.Row) -> Account:
    return Account(
        id=int(row["id"]),
        slug=str(row["slug"]),
        display_name=str(row["display_name"]),
        created_at=datetime.fromisoformat(str(row["created_at"])),
    )


def _row_to_auth_user(row: sqlite3.Row) -> AuthUser:
    return AuthUser(
        id=int(row["id"]),
        email=str(row["email"]),
        display_name=str(row["display_name"]),
        role=cast(UserRole, row["role"]),
        is_active=bool(row["is_active"]),
        password_hash=str(row["password_hash"]),
        totp_secret_enc=row["totp_secret_enc"],
        totp_enabled=bool(row["totp_enabled"]),
        last_totp_step=row["last_totp_step"],
        must_change_password=bool(row["must_change_password"]),
        failed_attempts=int(row["failed_attempts"]),
        locked_until=_parse_dt(row["locked_until"]),
        created_at=datetime.fromisoformat(str(row["created_at"])),
        updated_at=datetime.fromisoformat(str(row["updated_at"])),
    )


def _row_to_auth_session(row: sqlite3.Row) -> AuthSession:
    return AuthSession(
        id=int(row["id"]),
        user_id=int(row["user_id"]),
        token_hash=str(row["token_hash"]),
        remember_me=bool(row["remember_me"]),
        user_agent=str(row["user_agent"]),
        ip_address=str(row["ip_address"]),
        created_at=datetime.fromisoformat(str(row["created_at"])),
        last_seen_at=datetime.fromisoformat(str(row["last_seen_at"])),
        expires_at=datetime.fromisoformat(str(row["expires_at"])),
    )


def _row_to_auth_mfa_challenge(row: sqlite3.Row) -> AuthMfaChallenge:
    attempts = int(row["attempts"]) if "attempts" in set(row.keys()) else 0
    return AuthMfaChallenge(
        token_hash=str(row["token_hash"]),
        user_id=int(row["user_id"]),
        remember_me=bool(row["remember_me"]),
        expires_at=datetime.fromisoformat(str(row["expires_at"])),
        attempts=attempts,
    )


def _row_to_auth_passkey(row: sqlite3.Row) -> AuthPasskey:
    raw_transports = json.loads(str(row["transports_json"] or "[]"))
    transports = [str(t) for t in raw_transports] if isinstance(raw_transports, list) else []
    return AuthPasskey(
        id=int(row["id"]),
        user_id=int(row["user_id"]),
        credential_id=str(row["credential_id"]),
        public_key=bytes(row["public_key"]),
        sign_count=int(row["sign_count"]),
        transports=transports,
        aaguid=str(row["aaguid"]),
        label=str(row["label"]),
        created_at=datetime.fromisoformat(str(row["created_at"])),
        last_used_at=_parse_dt(row["last_used_at"]),
    )


def _row_to_auth_webauthn_challenge(row: sqlite3.Row) -> AuthWebAuthnChallenge:
    purpose = str(row["purpose"])
    if purpose not in ("register", "authenticate"):
        raise RepositoryError(f"Invalid webauthn challenge purpose: {purpose!r}")
    return AuthWebAuthnChallenge(
        token_hash=str(row["token_hash"]),
        user_id=int(row["user_id"]) if row["user_id"] is not None else None,
        purpose=cast(Any, purpose),
        challenge_b64=str(row["challenge_b64"]),
        remember_me=bool(row["remember_me"]),
        expires_at=datetime.fromisoformat(str(row["expires_at"])),
    )


def _row_to_user_preferences(row: sqlite3.Row) -> UserPreferences:
    preview_raw = row["show_article_preview"]
    delay_raw = row["auto_mark_read_delay_seconds"]
    return UserPreferences(
        user_id=int(row["user_id"]),
        show_article_preview=bool(preview_raw) if preview_raw is not None else None,
        auto_mark_read_mode=cast(AutoMarkReadMode | None, row["auto_mark_read_mode"]),
        auto_mark_read_delay_seconds=int(delay_raw) if delay_raw is not None else None,
        mobile_after_mark_read=cast(MobileAfterMarkRead | None, row["mobile_after_mark_read"]),
        share_button_action=cast(ShareButtonAction | None, row["share_button_action"]),
        updated_at=datetime.fromisoformat(str(row["updated_at"])),
    )


def _row_to_auth_recovery_code(row: sqlite3.Row) -> AuthRecoveryCode:
    return AuthRecoveryCode(
        id=int(row["id"]),
        user_id=int(row["user_id"]),
        code_hash=str(row["code_hash"]),
        used_at=_parse_dt(row["used_at"]),
    )


def _row_to_auth_invite(row: sqlite3.Row) -> AuthInvite:
    return AuthInvite(
        id=int(row["id"]),
        token_hash=str(row["token_hash"]),
        email=str(row["email"]),
        role=cast(UserRole, row["role"]),
        created_by_user_id=row["created_by_user_id"],
        created_at=datetime.fromisoformat(str(row["created_at"])),
        expires_at=datetime.fromisoformat(str(row["expires_at"])),
        used_at=_parse_dt(row["used_at"]),
    )


def _row_to_issue(row: sqlite3.Row) -> Issue:
    return Issue(
        id=int(row["id"]),
        run_id=int(row["run_id"]),
        created_at=datetime.fromisoformat(str(row["created_at"])),
        opened_at=_parse_dt(row["opened_at"]),
        story_count=int(row["story_count"]),
        provider=str(row["provider"]),
        model=str(row["model"]),
        prompt_version=str(row["prompt_version"]),
        input_tokens=int(row["input_tokens"]),
        output_tokens=int(row["output_tokens"]),
        account_id=int(row["account_id"]),
        request_id=row["request_id"],
    )


def _row_to_run(row: sqlite3.Row) -> Run:
    return Run(
        id=int(row["id"]),
        trigger=cast(RunTrigger, row["trigger"]),
        started_at=datetime.fromisoformat(str(row["started_at"])),
        finished_at=_parse_dt(row["finished_at"]),
        status=cast(RunStatus, row["status"]),
        feeds_ok=int(row["feeds_ok"]),
        feeds_failed=int(row["feeds_failed"]),
        new_articles=int(row["new_articles"]),
        llm_input_tokens=int(row["llm_input_tokens"]),
        error=row["error"],
        account_id=int(row["account_id"]),
        request_id=row["request_id"],
    )


class _LockedConnection:
    """Thread-safe wrapper around sqlite3.Connection using a reentrant lock."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self._raw = conn
        self._lock = lock

    @property
    def in_transaction(self) -> bool:
        with self._lock:
            return self._raw.in_transaction

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._raw.execute(sql, parameters)

    def close(self) -> None:
        with self._lock:
            self._raw.close()


class SqliteRepository:
    """SQLite implementation of the Repository port."""

    def __init__(self, db_path: Path | str) -> None:
        path = Path(db_path)
        if str(db_path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._lock = threading.RLock()
            raw_conn = sqlite3.connect(
                str(db_path),
                check_same_thread=False,
                isolation_level=None,
            )
            raw_conn.row_factory = sqlite3.Row
            self._conn = _LockedConnection(raw_conn, self._lock)
            self._conn.execute("PRAGMA busy_timeout=15000;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._run_migrations(path if str(db_path) != ":memory:" else None)
        except sqlite3.Error as exc:
            raise RepositoryError(f"Failed to initialize SQLite repository: {exc}") from exc

    def close(self) -> None:
        """Checkpoint WAL and close the underlying SQLite connection."""
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except sqlite3.Error as exc:
            _ = exc  # Best-effort WAL checkpoint on shutdown
        self._conn.close()

    def _run_migrations(self, db_file: Path | None = None) -> None:
        with self._migration_file_lock(db_file), self.transaction():
            current_version = int(self._conn.execute("PRAGMA user_version;").fetchone()[0])
            migration_files = sorted(_MIGRATIONS_DIR.glob("*.sql"))
            for mig_file in migration_files:
                version = int(mig_file.stem.split("_", 1)[0])
                if version > current_version:
                    sql = mig_file.read_text(encoding="utf-8")
                    for stmt in sql.split(";"):
                        cleaned = stmt.strip()
                        if cleaned:
                            self._conn.execute(cleaned)
                    if version == 4:
                        self._backfill_article_uuids()
                    self._conn.execute(f"PRAGMA user_version = {version};")
                    current_version = version

    @contextmanager
    def _migration_file_lock(self, db_file: Path | None) -> Iterator[None]:
        """Serialize DDL migrations across processes (e.g. supervisord multi-service boot)."""
        if db_file is None:
            yield
            return
        lock_path = db_file.with_name(f"{db_file.name}.migrate.lock")
        with lock_path.open("a+b") as fh:
            try:
                import fcntl

                flock = getattr(fcntl, "flock", None)
                lock_ex = getattr(fcntl, "LOCK_EX", 2)
                lock_un = getattr(fcntl, "LOCK_UN", 8)
                if flock is None:
                    yield
                    return
                flock(fh.fileno(), lock_ex)
                try:
                    yield
                finally:
                    flock(fh.fileno(), lock_un)
            except ImportError:
                yield

    def _backfill_article_uuids(self) -> None:
        rows = self._conn.execute(
            "SELECT id, canonical_url FROM articles WHERE uuid = '' OR uuid IS NULL"
        ).fetchall()
        for row in rows:
            self._conn.execute(
                "UPDATE articles SET uuid = ? WHERE id = ?",
                (article_uuid(str(row["canonical_url"])), int(row["id"])),
            )
        self._conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_articles_uuid ON articles(uuid);")

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Execute a block inside a SQLite transaction."""
        with self._lock:
            if self._conn.in_transaction:
                yield
                return
            try:
                self._conn.execute("BEGIN IMMEDIATE;")
                yield
                self._conn.execute("COMMIT;")
            except Exception as exc:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                if isinstance(exc, sqlite3.Error):
                    raise RepositoryError(f"Transaction failed: {exc}") from exc
                raise

    def upsert_account(self, slug: str, display_name: str, created_at: datetime) -> Account:
        """Insert or update an account by slug."""
        try:
            self._conn.execute(
                """
                INSERT INTO accounts (slug, display_name, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET display_name = excluded.display_name
                """,
                (slug, display_name, created_at.isoformat()),
            )
            row = self._conn.execute("SELECT * FROM accounts WHERE slug = ?", (slug,)).fetchone()
            return _row_to_account(row)
        except sqlite3.Error as exc:
            raise RepositoryError(f"upsert_account failed: {exc}") from exc

    def get_account(self, slug: str) -> Account | None:
        """Return an account by slug, or None if not found."""
        try:
            row = self._conn.execute("SELECT * FROM accounts WHERE slug = ?", (slug,)).fetchone()
            return _row_to_account(row) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_account failed: {exc}") from exc

    def list_accounts(self) -> list[Account]:
        """Return all accounts ordered by id."""
        try:
            rows = self._conn.execute("SELECT * FROM accounts ORDER BY id ASC").fetchall()
            return [_row_to_account(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_accounts failed: {exc}") from exc

    def upsert_feed(self, url: str, name: str, category: str) -> Feed:
        """Insert or update a feed by URL."""
        try:
            self._conn.execute(
                """
                INSERT INTO feeds (url, name, category)
                VALUES (?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET name = excluded.name, category = excluded.category
                """,
                (url, name, category),
            )
            row = self._conn.execute("SELECT * FROM feeds WHERE url = ?", (url,)).fetchone()
            return _row_to_feed(row)
        except sqlite3.Error as exc:
            raise RepositoryError(f"upsert_feed failed: {exc}") from exc

    def list_feeds(self) -> list[Feed]:
        """Return all feeds ordered by id."""
        try:
            rows = self._conn.execute("SELECT * FROM feeds ORDER BY id ASC").fetchall()
            return [_row_to_feed(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_feeds failed: {exc}") from exc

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
        try:
            self._conn.execute(
                """
                UPDATE feeds
                SET etag = ?, last_modified = ?, bootstrapped = ?,
                    consecutive_failures = ?, last_error = ?, last_checked_at = ?
                WHERE id = ?
                """,
                (
                    etag,
                    last_modified,
                    int(bootstrapped),
                    consecutive_failures,
                    last_error,
                    last_checked_at.isoformat(),
                    feed_id,
                ),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"update_feed_fetch failed: {exc}") from exc

    def is_article_known(self, feed_id: int, guid: str, url_hash: str) -> bool:
        """Check if an article exists by url_hash or (feed_id, guid)."""
        try:
            row = self._conn.execute(
                "SELECT 1 FROM articles WHERE url_hash = ? OR (feed_id = ? AND guid = ?) LIMIT 1",
                (url_hash, feed_id, guid),
            ).fetchone()
            return row is not None
        except sqlite3.Error as exc:
            raise RepositoryError(f"is_article_known failed: {exc}") from exc

    def insert_articles(self, articles: list[NewArticle]) -> list[Article]:
        """Insert new articles, ignoring duplicates on url_hash or (feed_id, guid)."""
        inserted: list[Article] = []
        try:
            for item in articles:
                art_uuid = item.uuid or article_uuid(item.canonical_url)
                rss_text = item.rss_text or item.rss_content or item.summary
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO articles (
                        feed_id, guid, canonical_url, url_hash, uuid, title, summary,
                        rss_content, rss_text, image_url, published_at, discovered_at,
                        saved_at, status, ignore_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.feed_id,
                        item.guid,
                        item.canonical_url,
                        item.url_hash,
                        art_uuid,
                        item.title,
                        item.summary,
                        item.rss_content,
                        rss_text,
                        item.image_url,
                        item.published_at.isoformat() if item.published_at else None,
                        item.discovered_at.isoformat(),
                        item.saved_at.isoformat() if item.saved_at else None,
                        item.status,
                        item.ignore_reason,
                    ),
                )
                if cur.rowcount > 0:
                    row = self._conn.execute(
                        "SELECT * FROM articles WHERE id = ?", (cur.lastrowid,)
                    ).fetchone()
                    inserted.append(_row_to_article(row))
            if inserted:
                self._refresh_feed_stats({a.feed_id for a in inserted})
            return inserted
        except sqlite3.Error as exc:
            raise RepositoryError(f"insert_articles failed: {exc}") from exc

    def get_article(self, article_id: int, *, user_id: int | None = None) -> Article | None:
        """Return a single article by id, or None if not found."""
        try:
            if user_id is None:
                row = self._conn.execute(
                    "SELECT * FROM articles WHERE id = ?", (article_id,)
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT a.id, a.feed_id, a.guid, a.canonical_url, a.url_hash, a.uuid, "
                    "a.title, a.summary, a.rss_content, a.rss_text, a.image_url, a.has_image, "
                    "a.extracted_text, a.extraction_method, a.compressed_text, a.compressed_at, "
                    "a.compression_provider, a.compression_model, a.compression_input_tokens, "
                    "a.compression_output_tokens, a.published_at, a.discovered_at, "
                    "uas.read_at AS read_at, uas.saved_at AS saved_at, "
                    "a.status, a.ignore_reason, a.attempts, a.issue_id, a.story_id "
                    "FROM articles a "
                    "LEFT JOIN user_article_states uas "
                    "  ON uas.article_id = a.id AND uas.user_id = ? "
                    "WHERE a.id = ?",
                    (user_id, article_id),
                ).fetchone()
            return _row_to_article(row) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_article failed: {exc}") from exc

    def list_pending_articles(self, limit: int) -> list[Article]:
        """Return pending articles ordered newest first."""
        try:
            rows = self._conn.execute(
                "SELECT * FROM articles WHERE status = 'pending' "
                "ORDER BY discovered_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [_row_to_article(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_pending_articles failed: {exc}") from exc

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
        try:
            if feed_ids is not None and not feed_ids:
                return []
            prefix = "a." if user_id is not None else ""
            read_col = "uas.read_at" if user_id is not None else "read_at"
            saved_col = "uas.saved_at" if user_id is not None else "saved_at"
            clauses: list[str] = []
            params: list[object] = []
            if user_id is not None:
                params.append(user_id)
            if from_ts is not None:
                clauses.append(f"COALESCE({prefix}published_at, {prefix}discovered_at) >= ?")
                params.append(from_ts.isoformat())
            if to_ts is not None:
                clauses.append(f"COALESCE({prefix}published_at, {prefix}discovered_at) <= ?")
                params.append(to_ts.isoformat())
            if feed_id is not None:
                clauses.append(f"{prefix}feed_id = ?")
                params.append(feed_id)
            elif feed_ids is not None:
                placeholders = ",".join("?" for _ in feed_ids)
                clauses.append(f"{prefix}feed_id IN ({placeholders})")
                params.extend(feed_ids)
            if only_unextracted:
                clauses.append(f"{prefix}extracted_text IS NULL")
            if only_uncompressed:
                clauses.append(f"{prefix}compressed_text IS NULL")
            if only_saved:
                clauses.append(f"{saved_col} IS NOT NULL")
            if only_unread:
                clauses.append(f"{read_col} IS NULL")
            elif read_since is not None:
                clauses.append(f"({read_col} IS NULL OR {read_col} >= ?)")
                params.append(read_since.isoformat())
            if not include_ignored:
                clauses.append(f"{prefix}status != 'ignored'")
            else:
                clauses.append(f"COALESCE({prefix}ignore_reason, '') != 'blocked'")
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            params.extend([limit, offset])
            direction = "ASC" if sort_order == "oldest" else "DESC"
            order_by = (
                f"{saved_col} {direction}, {prefix}id {direction}"
                if only_saved
                else f"COALESCE({prefix}published_at, {prefix}discovered_at) {direction}, "
                f"{prefix}id {direction}"
            )
            if user_id is None:
                sql = f"SELECT * FROM articles{where} ORDER BY {order_by} LIMIT ? OFFSET ?"  # noqa: S608
            else:
                sql = (
                    "SELECT a.id, a.feed_id, a.guid, a.canonical_url, a.url_hash, a.uuid, "  # noqa: S608
                    "a.title, a.summary, a.rss_content, a.rss_text, a.image_url, a.has_image, "
                    "a.extracted_text, a.extraction_method, a.compressed_text, a.compressed_at, "
                    "a.compression_provider, a.compression_model, a.compression_input_tokens, "
                    "a.compression_output_tokens, a.published_at, a.discovered_at, "
                    "uas.read_at AS read_at, uas.saved_at AS saved_at, "
                    "a.status, a.ignore_reason, a.attempts, a.issue_id, a.story_id "
                    "FROM articles a "
                    "LEFT JOIN user_article_states uas "
                    "  ON uas.article_id = a.id AND uas.user_id = ?"
                    f"{where} ORDER BY {order_by} LIMIT ? OFFSET ?"
                )
            rows = self._conn.execute(sql, params).fetchall()
            return [_row_to_article(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_articles_in_range failed: {exc}") from exc

    def _refresh_feed_stats(self, feed_ids: set[int] | None = None) -> None:
        """Recompute persisted article statistics on feeds from the articles table."""
        where_clause = ""
        params: list[object] = []
        if feed_ids is not None:
            if not feed_ids:
                return
            placeholders = ",".join("?" for _ in feed_ids)
            where_clause = f" WHERE id IN ({placeholders})"
            params.extend(sorted(feed_ids))
        self._conn.execute(
            f"""
            UPDATE feeds SET
                article_count = COALESCE(
                    (SELECT COUNT(*) FROM articles a
                     WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0
                ),
                read_count = COALESCE(
                    (SELECT SUM(CASE WHEN a.read_at IS NOT NULL THEN 1 ELSE 0 END)
                     FROM articles a
                     WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0
                ),
                unread_count = COALESCE(
                    (SELECT SUM(CASE WHEN a.read_at IS NULL THEN 1 ELSE 0 END)
                     FROM articles a
                     WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0
                ),
                extracted_count = COALESCE(
                    (SELECT SUM(CASE WHEN a.extracted_text IS NOT NULL THEN 1 ELSE 0 END)
                     FROM articles a
                     WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0
                ),
                unextracted_count = COALESCE(
                    (SELECT SUM(CASE WHEN a.extracted_text IS NULL THEN 1 ELSE 0 END)
                     FROM articles a
                     WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0
                ),
                compressed_count = COALESCE(
                    (SELECT SUM(CASE WHEN a.compressed_text IS NOT NULL THEN 1 ELSE 0 END)
                     FROM articles a
                     WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0
                ),
                uncompressed_count = COALESCE(
                    (SELECT SUM(CASE WHEN a.compressed_text IS NULL THEN 1 ELSE 0 END)
                     FROM articles a
                     WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0
                )
            {where_clause}
            """,  # noqa: S608
            params,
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
        try:
            prefix = "a." if user_id is not None else ""
            read_col = "uas.read_at" if user_id is not None else "read_at"
            clauses: list[str] = []
            if not include_ignored:
                clauses.append(f"{prefix}status != 'ignored'")
            else:
                clauses.append(f"COALESCE({prefix}ignore_reason, '') != 'blocked'")
            params: list[object] = []
            if user_id is not None:
                params.append(user_id)
            if from_ts is not None:
                clauses.append(f"COALESCE({prefix}published_at, {prefix}discovered_at) >= ?")
                params.append(from_ts.isoformat())
            if to_ts is not None:
                clauses.append(f"COALESCE({prefix}published_at, {prefix}discovered_at) <= ?")
                params.append(to_ts.isoformat())
            if only_unread:
                clauses.append(f"{read_col} IS NULL")
            elif read_since is not None:
                clauses.append(f"({read_col} IS NULL OR {read_col} >= ?)")
                params.append(read_since.isoformat())
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            join_sql = (
                " articles a LEFT JOIN user_article_states uas "
                "ON uas.article_id = a.id AND uas.user_id = ?"
                if user_id is not None
                else " articles"
            )
            rows = self._conn.execute(
                f"SELECT {prefix}feed_id AS feed_id, COUNT(*) AS total, "
                f"SUM(CASE WHEN {read_col} IS NOT NULL THEN 1 ELSE 0 END) AS read_cnt, "
                f"SUM(CASE WHEN {read_col} IS NULL THEN 1 ELSE 0 END) AS unread_cnt, "
                f"SUM(CASE WHEN {prefix}extracted_text IS NOT NULL THEN 1 ELSE 0 END) "
                f"AS extracted_cnt, "
                f"SUM(CASE WHEN {prefix}extracted_text IS NULL THEN 1 ELSE 0 END) "
                f"AS unextracted_cnt, "
                f"SUM(CASE WHEN {prefix}compressed_text IS NOT NULL THEN 1 ELSE 0 END) "
                f"AS compressed_cnt, "
                f"SUM(CASE WHEN {prefix}compressed_text IS NULL THEN 1 ELSE 0 END) "
                f"AS uncompressed_cnt "
                f"FROM{join_sql}{where} GROUP BY {prefix}feed_id",
                params,
            ).fetchall()
            return {
                int(r["feed_id"]): FeedArticleCounts(
                    total=int(r["total"]),
                    read=int(r["read_cnt"] or 0),
                    unread=int(r["unread_cnt"] or 0),
                    extracted=int(r["extracted_cnt"] or 0),
                    unextracted=int(r["unextracted_cnt"] or 0),
                    compressed=int(r["compressed_cnt"] or 0),
                    uncompressed=int(r["uncompressed_cnt"] or 0),
                )
                for r in rows
            }
        except sqlite3.Error as exc:
            raise RepositoryError(f"count_articles_by_feed failed: {exc}") from exc

    def count_unread_articles(self, *, user_id: int | None = None) -> int:
        """Return total unread articles across all feeds."""
        try:
            if user_id is None:
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(unread_count), 0) AS cnt FROM feeds"
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM articles a "
                    "LEFT JOIN user_article_states uas "
                    "  ON uas.article_id = a.id AND uas.user_id = ? "
                    "WHERE uas.read_at IS NULL AND COALESCE(a.ignore_reason, '') != 'blocked'",
                    (user_id,),
                ).fetchone()
            return int(row["cnt"] or 0) if row is not None else 0
        except sqlite3.Error as exc:
            raise RepositoryError(f"count_unread_articles failed: {exc}") from exc

    def count_saved_articles(self, *, user_id: int | None = None) -> int:
        """Return total saved articles (excluding blocked)."""
        try:
            if user_id is None:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM articles "
                    "WHERE saved_at IS NOT NULL AND COALESCE(ignore_reason, '') != 'blocked'"
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM articles a "
                    "INNER JOIN user_article_states uas "
                    "  ON uas.article_id = a.id AND uas.user_id = ? "
                    "WHERE uas.saved_at IS NOT NULL AND COALESCE(a.ignore_reason, '') != 'blocked'",
                    (user_id,),
                ).fetchone()
            return int(row["cnt"] or 0) if row is not None else 0
        except sqlite3.Error as exc:
            raise RepositoryError(f"count_saved_articles failed: {exc}") from exc

    def count_saved_articles_by_feed(self, *, user_id: int | None = None) -> dict[int, int]:
        """Return {feed_id: saved_count} for feeds with at least one saved article."""
        try:
            if user_id is None:
                rows = self._conn.execute(
                    "SELECT feed_id, COUNT(*) AS cnt FROM articles "
                    "WHERE saved_at IS NOT NULL AND COALESCE(ignore_reason, '') != 'blocked' "
                    "GROUP BY feed_id"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT a.feed_id AS feed_id, COUNT(*) AS cnt FROM articles a "
                    "INNER JOIN user_article_states uas "
                    "  ON uas.article_id = a.id AND uas.user_id = ? "
                    "WHERE uas.saved_at IS NOT NULL AND COALESCE(a.ignore_reason, '') != 'blocked' "
                    "GROUP BY a.feed_id",
                    (user_id,),
                ).fetchall()
            return {int(r["feed_id"]): int(r["cnt"]) for r in rows}
        except sqlite3.Error as exc:
            raise RepositoryError(f"count_saved_articles_by_feed failed: {exc}") from exc

    def set_article_saved(
        self, article_id: int, saved_at: datetime | None, *, user_id: int | None = None
    ) -> Article | None:
        """Set or clear an article's saved_at timestamp."""
        try:
            val = saved_at.isoformat() if saved_at is not None else None
            if user_id is None:
                cur = self._conn.execute(
                    "UPDATE articles SET saved_at = ? WHERE id = ?",
                    (val, article_id),
                )
                if cur.rowcount == 0:
                    return None
                return self.get_article(article_id)
            if self.get_article(article_id, user_id=user_id) is None:
                return None
            self._conn.execute(
                "INSERT INTO user_article_states (user_id, article_id, saved_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, article_id) DO UPDATE SET saved_at = excluded.saved_at",
                (user_id, article_id, val),
            )
            return self.get_article(article_id, user_id=user_id)
        except sqlite3.Error as exc:
            raise RepositoryError(f"set_article_saved failed: {exc}") from exc

    def set_article_read(
        self, article_id: int, read_at: datetime | None, *, user_id: int | None = None
    ) -> Article | None:
        """Set or clear an article's read_at timestamp and refresh its feed stats."""
        try:
            val = read_at.isoformat() if read_at is not None else None
            if user_id is None:
                cur = self._conn.execute(
                    "UPDATE articles SET read_at = ? WHERE id = ?",
                    (val, article_id),
                )
                if cur.rowcount == 0:
                    return None
                art = self.get_article(article_id)
                if art is not None:
                    self._refresh_feed_stats({art.feed_id})
                return art
            if self.get_article(article_id, user_id=user_id) is None:
                return None
            self._conn.execute(
                "INSERT INTO user_article_states (user_id, article_id, read_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, article_id) DO UPDATE SET read_at = excluded.read_at",
                (user_id, article_id, val),
            )
            return self.get_article(article_id, user_id=user_id)
        except sqlite3.Error as exc:
            raise RepositoryError(f"set_article_read failed: {exc}") from exc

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
        try:
            if feed_ids is not None and not feed_ids:
                return 0
            if user_id is None:
                clauses = ["read_at IS NULL", "COALESCE(ignore_reason, '') != 'blocked'"]
                params: list[object] = [read_at.isoformat()]
                if feed_id is not None:
                    clauses.append("feed_id = ?")
                    params.append(feed_id)
                elif feed_ids is not None:
                    placeholders = ",".join("?" for _ in feed_ids)
                    clauses.append(f"feed_id IN ({placeholders})")
                    params.extend(feed_ids)
                if from_ts is not None:
                    clauses.append("COALESCE(published_at, discovered_at) >= ?")
                    params.append(from_ts.isoformat())
                if to_ts is not None:
                    clauses.append("COALESCE(published_at, discovered_at) <= ?")
                    params.append(to_ts.isoformat())
                where = " AND ".join(clauses)
                cur = self._conn.execute(
                    f"UPDATE articles SET read_at = ? WHERE {where}",  # noqa: S608
                    params,
                )
                updated = int(cur.rowcount)
                if updated > 0:
                    if feed_id is not None:
                        self._refresh_feed_stats({feed_id})
                    elif feed_ids is not None:
                        self._refresh_feed_stats(set(feed_ids))
                    else:
                        self._refresh_feed_stats(None)
                return updated

            clauses = ["COALESCE(a.ignore_reason, '') != 'blocked'", "uas.read_at IS NULL"]
            params = [user_id, read_at.isoformat(), user_id]
            if feed_id is not None:
                clauses.append("a.feed_id = ?")
                params.append(feed_id)
            elif feed_ids is not None:
                placeholders = ",".join("?" for _ in feed_ids)
                clauses.append(f"a.feed_id IN ({placeholders})")
                params.extend(feed_ids)
            if from_ts is not None:
                clauses.append("COALESCE(a.published_at, a.discovered_at) >= ?")
                params.append(from_ts.isoformat())
            if to_ts is not None:
                clauses.append("COALESCE(a.published_at, a.discovered_at) <= ?")
                params.append(to_ts.isoformat())
            where = " AND ".join(clauses)
            cur = self._conn.execute(
                f"INSERT INTO user_article_states (user_id, article_id, read_at) "  # noqa: S608
                f"SELECT ?, a.id, ? FROM articles a "
                f"LEFT JOIN user_article_states uas "
                f"  ON uas.article_id = a.id AND uas.user_id = ? "
                f"WHERE {where} "
                f"ON CONFLICT(user_id, article_id) DO UPDATE SET read_at = excluded.read_at",
                params,
            )
            return int(cur.rowcount)
        except sqlite3.Error as exc:
            raise RepositoryError(f"mark_articles_read failed: {exc}") from exc

    def list_recent_delivered_articles(self, since: datetime) -> list[Article]:
        """Return delivered articles discovered at or after `since`."""
        try:
            rows = self._conn.execute(
                "SELECT * FROM articles WHERE status = 'delivered' AND discovered_at >= ? "
                "ORDER BY discovered_at DESC",
                (since.isoformat(),),
            ).fetchall()
            return [_row_to_article(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_recent_delivered_articles failed: {exc}") from exc

    def update_article_extraction(
        self,
        article_id: int,
        *,
        extracted_text: str | None,
        extraction_method: str | None,
        attempts: int,
        image_url: str | None = None,
    ) -> None:
        """Update extracted text, method, attempt count, and optional image_url."""
        try:
            self._conn.execute(
                """
                UPDATE articles
                SET extracted_text = ?, extraction_method = ?, attempts = ?,
                    image_url = COALESCE(?, image_url)
                WHERE id = ?
                """,
                (extracted_text, extraction_method, attempts, image_url, article_id),
            )
            row = self._conn.execute(
                "SELECT feed_id FROM articles WHERE id = ?", (article_id,)
            ).fetchone()
            if row is not None:
                self._refresh_feed_stats({int(row["feed_id"])})
        except sqlite3.Error as exc:
            raise RepositoryError(f"update_article_extraction failed: {exc}") from exc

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
        """Persist binary image data for an article and mark has_image=1."""
        try:
            cur = self._conn.execute(
                """
                INSERT INTO article_images (
                    article_id, position, source_url, alt_text, width, height,
                    content_hash, phash, content_type, data, size_bytes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(article_id, source_url) DO UPDATE SET
                    position = excluded.position,
                    alt_text = excluded.alt_text,
                    width = excluded.width,
                    height = excluded.height,
                    content_hash = excluded.content_hash,
                    phash = excluded.phash,
                    content_type = excluded.content_type,
                    data = excluded.data,
                    size_bytes = excluded.size_bytes
                RETURNING id
                """,
                (
                    article_id,
                    position,
                    source_url,
                    alt_text,
                    width,
                    height,
                    content_hash,
                    phash,
                    content_type,
                    sqlite3.Binary(data),
                    len(data),
                ),
            )
            row = cur.fetchone()
            image_id = int(row["id"]) if row is not None else 0
            if position == 0:
                self._conn.execute(
                    "UPDATE articles SET image_url = ?, has_image = 1 WHERE id = ?",
                    (source_url, article_id),
                )
            else:
                self._conn.execute(
                    "UPDATE articles SET image_url = COALESCE(image_url, ?), has_image = 1 "
                    "WHERE id = ?",
                    (source_url, article_id),
                )
            return image_id
        except sqlite3.Error as exc:
            raise RepositoryError(f"save_article_image failed: {exc}") from exc

    @staticmethod
    def _row_to_article_image(row: sqlite3.Row) -> ArticleImage:
        return ArticleImage(
            id=int(row["id"]),
            article_id=int(row["article_id"]),
            position=int(row["position"]),
            source_url=str(row["source_url"]),
            alt_text=str(row["alt_text"]),
            width=int(row["width"]) if row["width"] is not None else None,
            height=int(row["height"]) if row["height"] is not None else None,
            content_type=str(row["content_type"]),
            data=bytes(row["data"]),
            size_bytes=int(row["size_bytes"]),
            content_hash=str(row["content_hash"]),
            phash=str(row["phash"]),
        )

    def get_article_image(self, article_id: int) -> ArticleImage | None:
        """Return persisted lead binary image for an article, or None if absent."""
        try:
            row = self._conn.execute(
                "SELECT id, article_id, position, source_url, alt_text, width, height, "
                "content_hash, phash, content_type, data, size_bytes "
                "FROM article_images WHERE article_id = ? "
                "ORDER BY position ASC, id ASC LIMIT 1",
                (article_id,),
            ).fetchone()
            return self._row_to_article_image(row) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_article_image failed: {exc}") from exc

    def get_article_image_by_id(self, article_id: int, image_id: int) -> ArticleImage | None:
        """Return a specific persisted binary image for an article, or None if absent."""
        try:
            row = self._conn.execute(
                "SELECT id, article_id, position, source_url, alt_text, width, height, "
                "content_hash, phash, content_type, data, size_bytes "
                "FROM article_images WHERE article_id = ? AND id = ?",
                (article_id, image_id),
            ).fetchone()
            return self._row_to_article_image(row) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_article_image_by_id failed: {exc}") from exc

    def list_article_images_meta(self, article_id: int) -> list[ArticleImageMeta]:
        """Return ordered image metadata (without binary blobs) for an article."""
        try:
            rows = self._conn.execute(
                "SELECT id, article_id, position, source_url, alt_text, width, height, "
                "content_hash, phash, content_type, size_bytes "
                "FROM article_images WHERE article_id = ? "
                "ORDER BY position ASC, id ASC",
                (article_id,),
            ).fetchall()
            return [
                ArticleImageMeta(
                    id=int(r["id"]),
                    article_id=int(r["article_id"]),
                    position=int(r["position"]),
                    source_url=str(r["source_url"]),
                    alt_text=str(r["alt_text"]),
                    width=int(r["width"]) if r["width"] is not None else None,
                    height=int(r["height"]) if r["height"] is not None else None,
                    content_type=str(r["content_type"]),
                    size_bytes=int(r["size_bytes"]),
                    content_hash=str(r["content_hash"]),
                    phash=str(r["phash"]),
                )
                for r in rows
            ]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_article_images_meta failed: {exc}") from exc

    def count_article_images_bulk(self, article_ids: list[int]) -> dict[int, int]:
        """Return image counts keyed by article_id for the given article IDs."""
        if not article_ids:
            return {}
        try:
            placeholders = ",".join("?" for _ in article_ids)
            query = (
                "SELECT article_id, COUNT(*) AS cnt FROM article_images "  # noqa: S608 - parameterized placeholders only
                f"WHERE article_id IN ({placeholders}) GROUP BY article_id"
            )
            rows = self._conn.execute(query, tuple(article_ids)).fetchall()
            return {int(r["article_id"]): int(r["cnt"]) for r in rows}
        except sqlite3.Error as exc:
            raise RepositoryError(f"count_article_images_bulk failed: {exc}") from exc

    def update_feed_icon(
        self,
        feed_id: int,
        *,
        icon_key: str | None,
        checked_at: datetime,
    ) -> None:
        """Persist feed icon key + check timestamp and clean up superseded feed icons."""
        try:
            self._conn.execute(
                "UPDATE feeds SET icon_key = ?, icon_checked_at = ? WHERE id = ?",
                (icon_key, checked_at.isoformat(), feed_id),
            )
            prefix = f"feed:{feed_id}:%"
            if icon_key is not None and icon_key.startswith(f"feed:{feed_id}:"):
                self._conn.execute(
                    "DELETE FROM cached_icons WHERE icon_key LIKE ? AND icon_key != ?",
                    (prefix, icon_key),
                )
            else:
                self._conn.execute("DELETE FROM cached_icons WHERE icon_key LIKE ?", (prefix,))
        except sqlite3.Error as exc:
            raise RepositoryError(f"update_feed_icon failed: {exc}") from exc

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
        try:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO cached_icons (
                    icon_key, source_url, content_type, data, size_bytes, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    icon_key,
                    source_url,
                    content_type,
                    sqlite3.Binary(data),
                    len(data),
                    updated_at.isoformat(),
                ),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"save_cached_icon failed: {exc}") from exc

    def get_cached_icon(self, icon_key: str) -> CachedIcon | None:
        """Return a cached icon by key, or None if absent."""
        try:
            row = self._conn.execute(
                "SELECT icon_key, source_url, content_type, data, size_bytes, updated_at "
                "FROM cached_icons WHERE icon_key = ?",
                (icon_key,),
            ).fetchone()
            if row is None:
                return None
            return CachedIcon(
                icon_key=str(row["icon_key"]),
                source_url=row["source_url"],
                content_type=str(row["content_type"]),
                data=bytes(row["data"]),
                size_bytes=int(row["size_bytes"]),
                updated_at=datetime.fromisoformat(str(row["updated_at"])),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_cached_icon failed: {exc}") from exc

    def list_cached_icon_keys(self) -> set[str]:
        """Return all icon keys currently stored in cached_icons."""
        try:
            rows = self._conn.execute("SELECT icon_key FROM cached_icons").fetchall()
            return {str(r["icon_key"]) for r in rows}
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_cached_icon_keys failed: {exc}") from exc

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
        try:
            self._conn.execute(
                """
                UPDATE articles
                SET compressed_text = ?, compressed_at = ?,
                    compression_provider = ?, compression_model = ?,
                    compression_input_tokens = ?, compression_output_tokens = ?
                WHERE id = ?
                """,
                (
                    compressed_text,
                    compressed_at.isoformat(),
                    provider,
                    model,
                    input_tokens,
                    output_tokens,
                    article_id,
                ),
            )
            row = self._conn.execute(
                "SELECT feed_id FROM articles WHERE id = ?", (article_id,)
            ).fetchone()
            if row is not None:
                self._refresh_feed_stats({int(row["feed_id"])})
        except sqlite3.Error as exc:
            raise RepositoryError(f"update_article_compression failed: {exc}") from exc

    def mark_articles_ignored(self, article_ids: list[int], reason: str) -> None:
        """Mark articles as ignored with a reason."""
        if not article_ids:
            return
        try:
            placeholders = ",".join("?" for _ in article_ids)
            self._conn.execute(
                f"UPDATE articles SET status = 'ignored', ignore_reason = ? "  # noqa: S608
                f"WHERE id IN ({placeholders})",
                [reason, *article_ids],
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"mark_articles_ignored failed: {exc}") from exc

    def increment_article_attempts(self, article_ids: list[int]) -> None:
        """Increment the attempts counter for pending articles."""
        if not article_ids:
            return
        try:
            placeholders = ",".join("?" for _ in article_ids)
            self._conn.execute(
                f"UPDATE articles SET attempts = attempts + 1 WHERE id IN ({placeholders})",  # noqa: S608
                article_ids,
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"increment_article_attempts failed: {exc}") from exc

    def create_run(
        self,
        trigger: RunTrigger,
        started_at: datetime,
        *,
        account_id: int = 1,
        request_id: str | None = None,
    ) -> Run:
        """Create a new running Run record."""
        try:
            cur = self._conn.execute(
                "INSERT INTO runs (trigger, started_at, status, account_id, request_id) "
                "VALUES (?, ?, 'running', ?, ?)",
                (trigger, started_at.isoformat(), account_id, request_id),
            )
            return Run(
                id=int(cur.lastrowid or 0),
                trigger=trigger,
                started_at=started_at,
                status="running",
                account_id=account_id,
                request_id=request_id,
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"create_run failed: {exc}") from exc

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
        try:
            self._conn.execute(
                """
                UPDATE runs
                SET finished_at = ?, status = ?, feeds_ok = ?, feeds_failed = ?,
                    new_articles = ?, llm_input_tokens = ?, error = ?
                WHERE id = ?
                """,
                (
                    finished_at.isoformat(),
                    status,
                    feeds_ok,
                    feeds_failed,
                    new_articles,
                    llm_input_tokens,
                    error,
                    run_id,
                ),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"finish_run failed: {exc}") from exc

    def list_runs(
        self,
        limit: int = 10,
        *,
        account_id: int | None = None,
        request_id: str | None = None,
    ) -> list[Run]:
        """Return recent runs ordered newest first, optionally filtered by account/request."""
        try:
            clauses: list[str] = []
            params: list[object] = []
            if account_id is not None:
                clauses.append("account_id = ?")
                params.append(account_id)
            if request_id is not None:
                clauses.append("request_id = ?")
                params.append(request_id)
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(limit)
            rows = self._conn.execute(
                f"SELECT * FROM runs{where} ORDER BY started_at DESC, id DESC LIMIT ?",  # noqa: S608
                params,
            ).fetchall()
            return [_row_to_run(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_runs failed: {exc}") from exc

    def get_last_successful_run(self) -> Run | None:
        """Return the most recent run with status 'ok' or 'partial'."""
        try:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE status IN ('ok', 'partial') "
                "ORDER BY finished_at DESC, id DESC LIMIT 1"
            ).fetchone()
            return _row_to_run(row) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_last_successful_run failed: {exc}") from exc

    def recover_stale_runs(self, now: datetime) -> int:
        """Mark any leftover 'running' rows as 'failed' on startup."""
        try:
            cur = self._conn.execute(
                "UPDATE runs SET status = 'failed', finished_at = ?, "
                "error = 'Recovered stale run on startup' WHERE status = 'running'",
                (now.isoformat(),),
            )
            return int(cur.rowcount)
        except sqlite3.Error as exc:
            raise RepositoryError(f"recover_stale_runs failed: {exc}") from exc

    def prune_old_runs(self, keep_latest: int) -> int:
        """Delete old runs not referenced by any surviving Issue beyond `keep_latest`."""
        if keep_latest < 1:
            return 0
        try:
            rows = self._conn.execute(
                "SELECT id FROM runs ORDER BY started_at DESC, id DESC LIMIT -1 OFFSET ?",
                (keep_latest,),
            ).fetchall()
            candidate_ids = [int(r["id"]) for r in rows]
            if not candidate_ids:
                return 0
            placeholders = ",".join("?" for _ in candidate_ids)
            cur = self._conn.execute(
                f"DELETE FROM runs WHERE id IN ({placeholders}) "  # noqa: S608
                f"AND id NOT IN (SELECT run_id FROM issues)",
                candidate_ids,
            )
            return int(cur.rowcount)
        except sqlite3.Error as exc:
            raise RepositoryError(f"prune_old_runs failed: {exc}") from exc

    def list_recent_articles(self, limit: int = 50) -> list[Article]:
        """Return most recently discovered articles for diagnostics."""
        try:
            rows = self._conn.execute(
                "SELECT * FROM articles ORDER BY discovered_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [_row_to_article(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_recent_articles failed: {exc}") from exc

    def count_articles_by_status(self) -> ArticleCounts:
        """Return total article counts grouped by status."""
        try:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM articles GROUP BY status"
            ).fetchall()
            counts = {str(r["status"]): int(r["cnt"]) for r in rows}
            return ArticleCounts(
                pending=counts.get("pending", 0),
                delivered=counts.get("delivered", 0),
                ignored=counts.get("ignored", 0),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"count_articles_by_status failed: {exc}") from exc

    def get_token_usage_since(self, since: datetime) -> list[ModelTokenUsage]:
        """Return aggregated token counts per model for issues created at or after `since`."""
        try:
            rows = self._conn.execute(
                "SELECT model, COALESCE(SUM(input_tokens), 0) AS in_tok, "
                "COALESCE(SUM(output_tokens), 0) AS out_tok "
                "FROM issues WHERE created_at >= ? GROUP BY model ORDER BY model ASC",
                (since.isoformat(),),
            ).fetchall()
            return [
                ModelTokenUsage(
                    model=str(r["model"]),
                    input_tokens=int(r["in_tok"]),
                    output_tokens=int(r["out_tok"]),
                )
                for r in rows
            ]
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_token_usage_since failed: {exc}") from exc

    def prune_article_text(self, older_than: datetime) -> int:
        """Null out article.extracted_text and delete old image blobs while keeping rows."""
        try:
            saved_clause = (
                "saved_at IS NULL AND NOT EXISTS ("
                "SELECT 1 FROM user_article_states uas "
                "WHERE uas.article_id = articles.id AND uas.saved_at IS NOT NULL"
                ")"
            )
            self._conn.execute(
                "DELETE FROM article_images "  # noqa: S608
                "WHERE article_id IN ("
                f"SELECT id FROM articles WHERE discovered_at < ? AND {saved_clause}"
                ")",
                (older_than.isoformat(),),
            )
            self._conn.execute(
                f"UPDATE articles SET has_image = 0 "  # noqa: S608
                f"WHERE discovered_at < ? AND has_image = 1 AND {saved_clause}",
                (older_than.isoformat(),),
            )
            cur = self._conn.execute(
                f"UPDATE articles SET extracted_text = NULL "  # noqa: S608
                f"WHERE discovered_at < ? AND extracted_text IS NOT NULL AND {saved_clause}",
                (older_than.isoformat(),),
            )
            pruned = int(cur.rowcount)
            if pruned > 0:
                self._refresh_feed_stats(None)
            return pruned
        except sqlite3.Error as exc:
            raise RepositoryError(f"prune_article_text failed: {exc}") from exc

    def delete_old_articles(self, older_than: datetime) -> int:
        """Delete articles older than `older_than` that are not referenced by an Issue."""
        try:
            cur = self._conn.execute(
                "DELETE FROM articles WHERE discovered_at < ? AND issue_id IS NULL "
                "AND saved_at IS NULL AND NOT EXISTS ("
                "SELECT 1 FROM user_article_states uas "
                "WHERE uas.article_id = articles.id AND uas.saved_at IS NOT NULL"
                ")",
                (older_than.isoformat(),),
            )
            deleted = int(cur.rowcount)
            if deleted > 0:
                self._refresh_feed_stats(None)
            return deleted
        except sqlite3.Error as exc:
            raise RepositoryError(f"delete_old_articles failed: {exc}") from exc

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
        """Create an Issue, its Story rows, and mark covered articles delivered."""
        try:
            cur = self._conn.execute(
                """
                INSERT INTO issues (
                    run_id, created_at, story_count, provider, model,
                    prompt_version, input_tokens, output_tokens, account_id, request_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    created_at.isoformat(),
                    len(stories),
                    provider,
                    model,
                    prompt_version,
                    input_tokens,
                    output_tokens,
                    account_id,
                    request_id,
                ),
            )
            issue_id = int(cur.lastrowid or 0)
            for pos, story in enumerate(stories):
                s_cur = self._conn.execute(
                    """
                    INSERT INTO stories (
                        issue_id, position, kind, headline, category,
                        tldr, key_points_json, primary_article_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        issue_id,
                        pos,
                        story.kind,
                        story.headline,
                        story.category,
                        story.tldr,
                        json.dumps(story.key_points),
                        story.primary_article_id,
                    ),
                )
                story_id = int(s_cur.lastrowid or 0)
                if story.covered_article_ids:
                    placeholders = ",".join("?" for _ in story.covered_article_ids)
                    self._conn.execute(
                        f"UPDATE articles SET status = 'delivered', issue_id = ?, story_id = ? "  # noqa: S608
                        f"WHERE id IN ({placeholders})",
                        [issue_id, story_id, *story.covered_article_ids],
                    )
            return Issue(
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
        except sqlite3.Error as exc:
            raise RepositoryError(f"create_issue failed: {exc}") from exc

    def get_issue(self, issue_id: int) -> IssueView | None:
        """Return IssueView for issue_id, or None if not found."""
        try:
            row = self._conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
            if row is None:
                return None
            issue = _row_to_issue(row)
            story_rows = self._conn.execute(
                "SELECT * FROM stories WHERE issue_id = ? ORDER BY position ASC",
                (issue_id,),
            ).fetchall()
            article_rows = self._conn.execute(
                "SELECT * FROM articles WHERE issue_id = ?",
                (issue_id,),
            ).fetchall()
            articles_by_id = {int(r["id"]): _row_to_article(r) for r in article_rows}
            feeds_by_id = {f.id: f for f in self.list_feeds()}
            stories: list[Story] = []
            for sr in story_rows:
                sid = int(sr["id"])
                covered = [int(ar["id"]) for ar in article_rows if ar["story_id"] == sid] or [
                    int(sr["primary_article_id"])
                ]
                stories.append(
                    Story(
                        headline=str(sr["headline"]),
                        category=str(sr["category"]),
                        tldr=str(sr["tldr"]),
                        key_points=json.loads(str(sr["key_points_json"])),
                        primary_article_id=int(sr["primary_article_id"]),
                        covered_article_ids=covered,
                        kind=cast(ClusterKind, sr["kind"]),
                    )
                )
            return IssueView(
                issue=issue,
                stories=stories,
                articles_by_id=articles_by_id,
                feeds_by_id=feeds_by_id,
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_issue failed: {exc}") from exc

    def list_issues(
        self,
        *,
        account_id: int | None = None,
        request_id: str | None = None,
    ) -> list[Issue]:
        """Return issues ordered newest first, optionally filtered by account/request."""
        try:
            clauses: list[str] = []
            params: list[object] = []
            if account_id is not None:
                clauses.append("account_id = ?")
                params.append(account_id)
            if request_id is not None:
                clauses.append("request_id = ?")
                params.append(request_id)
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self._conn.execute(
                f"SELECT * FROM issues{where} ORDER BY created_at DESC",  # noqa: S608
                params,
            ).fetchall()
            return [_row_to_issue(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_issues failed: {exc}") from exc

    def mark_issue_opened(self, issue_id: int, opened_at: datetime) -> None:
        """Set opened_at if currently NULL."""
        try:
            self._conn.execute(
                "UPDATE issues SET opened_at = ? WHERE id = ? AND opened_at IS NULL",
                (opened_at.isoformat(), issue_id),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"mark_issue_opened failed: {exc}") from exc

    def prune_old_issues(self, keep_latest: int) -> int:
        """Delete issues & stories beyond the newest `keep_latest`, keeping article memory."""
        if keep_latest < 1:
            return 0
        try:
            rows = self._conn.execute(
                "SELECT id FROM issues ORDER BY created_at DESC, id DESC LIMIT -1 OFFSET ?",
                (keep_latest,),
            ).fetchall()
            old_ids = [int(r["id"]) for r in rows]
            if not old_ids:
                return 0
            placeholders = ",".join("?" for _ in old_ids)
            self._conn.execute(
                f"UPDATE articles SET issue_id = NULL, story_id = NULL "  # noqa: S608
                f"WHERE issue_id IN ({placeholders})",
                old_ids,
            )
            self._conn.execute(
                f"DELETE FROM stories WHERE issue_id IN ({placeholders})",  # noqa: S608
                old_ids,
            )
            self._conn.execute(
                f"DELETE FROM issues WHERE id IN ({placeholders})",  # noqa: S608
                old_ids,
            )
            return len(old_ids)
        except sqlite3.Error as exc:
            raise RepositoryError(f"prune_old_issues failed: {exc}") from exc

    # --- Auth & Multi-User State ---

    def get_auth_user_by_email(self, email: str) -> AuthUser | None:
        """Return an auth user by normalized email, or None."""
        try:
            row = self._conn.execute(
                "SELECT * FROM auth_users WHERE email = ?",
                (email.strip().lower(),),
            ).fetchone()
            return _row_to_auth_user(row) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_auth_user_by_email failed: {exc}") from exc

    def get_auth_user_by_id(self, user_id: int) -> AuthUser | None:
        """Return an auth user by id, or None."""
        try:
            row = self._conn.execute(
                "SELECT * FROM auth_users WHERE id = ?",
                (user_id,),
            ).fetchone()
            return _row_to_auth_user(row) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_auth_user_by_id failed: {exc}") from exc

    def get_primary_auth_user(self) -> AuthUser | None:
        """Return the first created auth user (bootstrap admin), or None."""
        try:
            row = self._conn.execute("SELECT * FROM auth_users ORDER BY id ASC LIMIT 1").fetchone()
            return _row_to_auth_user(row) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_primary_auth_user failed: {exc}") from exc

    def list_auth_users(self) -> list[AuthUser]:
        """Return all auth users ordered by id."""
        try:
            rows = self._conn.execute("SELECT * FROM auth_users ORDER BY id ASC").fetchall()
            return [_row_to_auth_user(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_auth_users failed: {exc}") from exc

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
        try:
            now_iso = created_at.isoformat()
            cur = self._conn.execute(
                """
                INSERT INTO auth_users (
                    email, display_name, role, is_active, password_hash,
                    must_change_password, created_at, updated_at
                )
                VALUES (?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    email.strip().lower(),
                    display_name.strip(),
                    role,
                    password_hash,
                    int(must_change_password),
                    now_iso,
                    now_iso,
                ),
            )
            user_id = int(cur.lastrowid or 0)
            user = self.get_auth_user_by_id(user_id)
            if user is None:
                raise RepositoryError("create_auth_user failed to read back row")
            return user
        except sqlite3.Error as exc:
            raise RepositoryError(f"create_auth_user failed: {exc}") from exc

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
        try:
            updates: list[str] = ["updated_at = ?"]
            params: list[object] = [updated_at.isoformat()]
            if email is not None:
                updates.append("email = ?")
                params.append(email.strip().lower())
            if display_name is not None:
                updates.append("display_name = ?")
                params.append(display_name.strip())
            if password_hash is not None:
                updates.append("password_hash = ?")
                params.append(password_hash)
            if must_change_password is not None:
                updates.append("must_change_password = ?")
                params.append(int(must_change_password))
            params.append(user_id)
            self._conn.execute(
                f"UPDATE auth_users SET {', '.join(updates)} WHERE id = ?",  # noqa: S608
                params,
            )
            user = self.get_auth_user_by_id(user_id)
            if user is None:
                raise RepositoryError(f"Auth user {user_id} not found")
            return user
        except sqlite3.Error as exc:
            raise RepositoryError(f"update_auth_user_credentials failed: {exc}") from exc

    def update_auth_user_admin_fields(
        self,
        user_id: int,
        *,
        role: UserRole | None = None,
        is_active: bool | None = None,
        updated_at: datetime,
    ) -> AuthUser:
        """Update role or is_active flag on an auth user."""
        try:
            updates: list[str] = ["updated_at = ?"]
            params: list[object] = [updated_at.isoformat()]
            if role is not None:
                updates.append("role = ?")
                params.append(role)
            if is_active is not None:
                updates.append("is_active = ?")
                params.append(int(is_active))
            params.append(user_id)
            self._conn.execute(
                f"UPDATE auth_users SET {', '.join(updates)} WHERE id = ?",  # noqa: S608
                params,
            )
            user = self.get_auth_user_by_id(user_id)
            if user is None:
                raise RepositoryError(f"Auth user {user_id} not found")
            return user
        except sqlite3.Error as exc:
            raise RepositoryError(f"update_auth_user_admin_fields failed: {exc}") from exc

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
        try:
            self._conn.execute(
                "UPDATE auth_users SET totp_secret_enc = ?, totp_enabled = ?, "
                "last_totp_step = ?, updated_at = ? WHERE id = ?",
                (
                    totp_secret_enc,
                    int(totp_enabled),
                    last_totp_step,
                    updated_at.isoformat(),
                    user_id,
                ),
            )
            user = self.get_auth_user_by_id(user_id)
            if user is None:
                raise RepositoryError(f"Auth user {user_id} not found")
            return user
        except sqlite3.Error as exc:
            raise RepositoryError(f"update_auth_user_totp failed: {exc}") from exc

    def record_auth_failure(
        self,
        user_id: int,
        *,
        failed_attempts: int,
        locked_until: datetime | None,
        updated_at: datetime,
    ) -> None:
        """Record a failed login/TOTP attempt and optional lockout timestamp."""
        try:
            self._conn.execute(
                "UPDATE auth_users SET failed_attempts = ?, locked_until = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    failed_attempts,
                    locked_until.isoformat() if locked_until is not None else None,
                    updated_at.isoformat(),
                    user_id,
                ),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"record_auth_failure failed: {exc}") from exc

    def reset_auth_failures(self, user_id: int, updated_at: datetime) -> None:
        """Clear failed_attempts and locked_until after successful auth."""
        try:
            self._conn.execute(
                "UPDATE auth_users SET failed_attempts = 0, locked_until = NULL, updated_at = ? "
                "WHERE id = ?",
                (updated_at.isoformat(), user_id),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"reset_auth_failures failed: {exc}") from exc

    def record_totp_step(self, user_id: int, step: int, updated_at: datetime) -> None:
        """Persist the latest accepted TOTP time step for replay protection."""
        try:
            self._conn.execute(
                "UPDATE auth_users SET last_totp_step = ?, updated_at = ? WHERE id = ?",
                (step, updated_at.isoformat(), user_id),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"record_totp_step failed: {exc}") from exc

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
        try:
            now_iso = created_at.isoformat()
            cur = self._conn.execute(
                """
                INSERT INTO auth_sessions (
                    user_id, token_hash, remember_me, user_agent, ip_address,
                    created_at, last_seen_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    token_hash,
                    int(remember_me),
                    user_agent[:256],
                    ip_address[:64],
                    now_iso,
                    now_iso,
                    expires_at.isoformat(),
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM auth_sessions WHERE id = ?", (int(cur.lastrowid or 0),)
            ).fetchone()
            if row is None:
                raise RepositoryError("create_session failed to read back row")
            return _row_to_auth_session(row)
        except sqlite3.Error as exc:
            raise RepositoryError(f"create_session failed: {exc}") from exc

    def get_session_by_token_hash(self, token_hash: str) -> AuthSession | None:
        """Look up a session by its SHA-256 token hash."""
        try:
            row = self._conn.execute(
                "SELECT * FROM auth_sessions WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            return _row_to_auth_session(row) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_session_by_token_hash failed: {exc}") from exc

    def touch_session(
        self, session_id: int, *, last_seen_at: datetime, expires_at: datetime
    ) -> None:
        """Update last_seen_at and sliding expires_at on an active session."""
        try:
            self._conn.execute(
                "UPDATE auth_sessions SET last_seen_at = ?, expires_at = ? WHERE id = ?",
                (last_seen_at.isoformat(), expires_at.isoformat(), session_id),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"touch_session failed: {exc}") from exc

    def list_sessions(self, user_id: int) -> list[AuthSession]:
        """List active sessions for a user, newest seen first."""
        try:
            rows = self._conn.execute(
                "SELECT * FROM auth_sessions WHERE user_id = ? ORDER BY last_seen_at DESC",
                (user_id,),
            ).fetchall()
            return [_row_to_auth_session(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_sessions failed: {exc}") from exc

    def delete_session(self, session_id: int, user_id: int) -> bool:
        """Delete a single session owned by user_id."""
        try:
            cur = self._conn.execute(
                "DELETE FROM auth_sessions WHERE id = ? AND user_id = ?",
                (session_id, user_id),
            )
            return int(cur.rowcount) > 0
        except sqlite3.Error as exc:
            raise RepositoryError(f"delete_session failed: {exc}") from exc

    def delete_session_by_token_hash(self, token_hash: str) -> None:
        """Delete a session matching token_hash (logout)."""
        try:
            self._conn.execute(
                "DELETE FROM auth_sessions WHERE token_hash = ?",
                (token_hash,),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"delete_session_by_token_hash failed: {exc}") from exc

    def delete_other_sessions(self, user_id: int, keep_session_id: int) -> int:
        """Revoke all sessions for user_id except keep_session_id."""
        try:
            cur = self._conn.execute(
                "DELETE FROM auth_sessions WHERE user_id = ? AND id != ?",
                (user_id, keep_session_id),
            )
            return int(cur.rowcount)
        except sqlite3.Error as exc:
            raise RepositoryError(f"delete_other_sessions failed: {exc}") from exc

    def delete_all_sessions(self, user_id: int | None = None) -> int:
        """Revoke all sessions for user_id, or for every user if user_id is None."""
        try:
            if user_id is None:
                cur = self._conn.execute("DELETE FROM auth_sessions")
            else:
                cur = self._conn.execute(
                    "DELETE FROM auth_sessions WHERE user_id = ?",
                    (user_id,),
                )
            return int(cur.rowcount)
        except sqlite3.Error as exc:
            raise RepositoryError(f"delete_all_sessions failed: {exc}") from exc

    def prune_expired_auth_records(self, now: datetime) -> int:
        """Remove expired sessions, challenges, and expired/used invites."""
        try:
            now_iso = now.isoformat()
            c1 = self._conn.execute(
                "DELETE FROM auth_sessions WHERE expires_at <= ?", (now_iso,)
            ).rowcount
            c2 = self._conn.execute(
                "DELETE FROM auth_mfa_challenges WHERE expires_at <= ?", (now_iso,)
            ).rowcount
            c3 = self._conn.execute(
                "DELETE FROM auth_webauthn_challenges WHERE expires_at <= ?", (now_iso,)
            ).rowcount
            c4 = self._conn.execute(
                "DELETE FROM auth_invites WHERE expires_at <= ? OR used_at IS NOT NULL",
                (now_iso,),
            ).rowcount
            return int(c1) + int(c2) + int(c3) + int(c4)
        except sqlite3.Error as exc:
            raise RepositoryError(f"prune_expired_auth_records failed: {exc}") from exc

    def create_mfa_challenge(
        self,
        *,
        token_hash: str,
        user_id: int,
        remember_me: bool,
        expires_at: datetime,
    ) -> AuthMfaChallenge:
        """Store a short-lived MFA challenge between password and TOTP steps."""
        try:
            self._conn.execute(
                "INSERT INTO auth_mfa_challenges (token_hash, user_id, remember_me, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (token_hash, user_id, int(remember_me), expires_at.isoformat()),
            )
            return AuthMfaChallenge(
                token_hash=token_hash,
                user_id=user_id,
                remember_me=remember_me,
                expires_at=expires_at,
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"create_mfa_challenge failed: {exc}") from exc

    def consume_mfa_challenge(self, token_hash: str, now: datetime) -> AuthMfaChallenge | None:
        """Look up a non-expired MFA challenge (caller deletes on success)."""
        try:
            row = self._conn.execute(
                "SELECT * FROM auth_mfa_challenges WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            challenge = _row_to_auth_mfa_challenge(row)
            if challenge.expires_at <= now:
                self._conn.execute(
                    "DELETE FROM auth_mfa_challenges WHERE token_hash = ?", (token_hash,)
                )
                return None
            return challenge
        except sqlite3.Error as exc:
            raise RepositoryError(f"consume_mfa_challenge failed: {exc}") from exc

    def delete_mfa_challenge(self, token_hash: str) -> None:
        """Delete an MFA challenge once redeemed."""
        try:
            self._conn.execute(
                "DELETE FROM auth_mfa_challenges WHERE token_hash = ?", (token_hash,)
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"delete_mfa_challenge failed: {exc}") from exc

    def replace_recovery_codes(self, user_id: int, code_hashes: list[str]) -> None:
        """Replace all recovery codes for a user."""
        try:
            self._conn.execute("DELETE FROM auth_recovery_codes WHERE user_id = ?", (user_id,))
            for h in code_hashes:
                self._conn.execute(
                    "INSERT INTO auth_recovery_codes (user_id, code_hash) VALUES (?, ?)",
                    (user_id, h),
                )
        except sqlite3.Error as exc:
            raise RepositoryError(f"replace_recovery_codes failed: {exc}") from exc

    def list_unused_recovery_codes(self, user_id: int) -> list[AuthRecoveryCode]:
        """Return unused recovery codes for a user."""
        try:
            rows = self._conn.execute(
                "SELECT * FROM auth_recovery_codes WHERE user_id = ? AND used_at IS NULL",
                (user_id,),
            ).fetchall()
            return [_row_to_auth_recovery_code(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_unused_recovery_codes failed: {exc}") from exc

    def mark_recovery_code_used(self, code_id: int, used_at: datetime) -> None:
        """Mark a one-time recovery code as consumed."""
        try:
            self._conn.execute(
                "UPDATE auth_recovery_codes SET used_at = ? WHERE id = ?",
                (used_at.isoformat(), code_id),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"mark_recovery_code_used failed: {exc}") from exc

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
        try:
            cur = self._conn.execute(
                """
                INSERT INTO auth_invites (
                    token_hash, email, role, created_by_user_id, created_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    token_hash,
                    email.strip().lower(),
                    role,
                    created_by_user_id,
                    created_at.isoformat(),
                    expires_at.isoformat(),
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM auth_invites WHERE id = ?", (int(cur.lastrowid or 0),)
            ).fetchone()
            if row is None:
                raise RepositoryError("create_invite failed to read back row")
            return _row_to_auth_invite(row)
        except sqlite3.Error as exc:
            raise RepositoryError(f"create_invite failed: {exc}") from exc

    def get_invite_by_token_hash(self, token_hash: str) -> AuthInvite | None:
        """Return an invite by token hash, or None."""
        try:
            row = self._conn.execute(
                "SELECT * FROM auth_invites WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            return _row_to_auth_invite(row) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_invite_by_token_hash failed: {exc}") from exc

    def list_pending_invites(self, now: datetime) -> list[AuthInvite]:
        """List unused, non-expired invites."""
        try:
            rows = self._conn.execute(
                "SELECT * FROM auth_invites WHERE used_at IS NULL AND expires_at > ? "
                "ORDER BY created_at DESC",
                (now.isoformat(),),
            ).fetchall()
            return [_row_to_auth_invite(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_pending_invites failed: {exc}") from exc

    def mark_invite_used(self, invite_id: int, used_at: datetime) -> None:
        """Mark an invite as redeemed."""
        try:
            self._conn.execute(
                "UPDATE auth_invites SET used_at = ? WHERE id = ?",
                (used_at.isoformat(), invite_id),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"mark_invite_used failed: {exc}") from exc

    def delete_invite(self, invite_id: int) -> bool:
        """Revoke/delete a pending invite."""
        try:
            cur = self._conn.execute("DELETE FROM auth_invites WHERE id = ?", (invite_id,))
            return int(cur.rowcount) > 0
        except sqlite3.Error as exc:
            raise RepositoryError(f"delete_invite failed: {exc}") from exc

    def migrate_legacy_article_states_to_user(self, user_id: int) -> int:
        """Copy pre-multi-user articles.read_at/saved_at into user_article_states once."""
        try:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO user_article_states "
                "(user_id, article_id, read_at, saved_at) "
                "SELECT ?, id, read_at, saved_at FROM articles "
                "WHERE read_at IS NOT NULL OR saved_at IS NOT NULL",
                (user_id,),
            )
            return int(cur.rowcount)
        except sqlite3.Error as exc:
            raise RepositoryError(f"migrate_legacy_article_states_to_user failed: {exc}") from exc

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
        try:
            cur = self._conn.execute(
                """
                INSERT INTO auth_passkeys (
                    user_id, credential_id, public_key, sign_count,
                    transports_json, aaguid, label, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    credential_id,
                    sqlite3.Binary(public_key),
                    sign_count,
                    json.dumps(transports),
                    aaguid,
                    label,
                    created_at.isoformat(),
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM auth_passkeys WHERE id = ?", (int(cur.lastrowid or 0),)
            ).fetchone()
            if row is None:
                raise RepositoryError("create_passkey failed to read back row")
            return _row_to_auth_passkey(row)
        except sqlite3.Error as exc:
            raise RepositoryError(f"create_passkey failed: {exc}") from exc

    def list_passkeys(self, user_id: int) -> list[AuthPasskey]:
        """List all registered passkeys for a user."""
        try:
            rows = self._conn.execute(
                "SELECT * FROM auth_passkeys WHERE user_id = ? ORDER BY created_at DESC, id DESC",
                (user_id,),
            ).fetchall()
            return [_row_to_auth_passkey(r) for r in rows]
        except sqlite3.Error as exc:
            raise RepositoryError(f"list_passkeys failed: {exc}") from exc

    def count_passkeys(self, user_id: int) -> int:
        """Return the number of registered passkeys for a user."""
        try:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM auth_passkeys WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0
        except sqlite3.Error as exc:
            raise RepositoryError(f"count_passkeys failed: {exc}") from exc

    def get_passkey_by_credential_id(self, credential_id: str) -> AuthPasskey | None:
        """Look up a passkey by its base64url credential_id."""
        try:
            row = self._conn.execute(
                "SELECT * FROM auth_passkeys WHERE credential_id = ?",
                (credential_id,),
            ).fetchone()
            return _row_to_auth_passkey(row) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_passkey_by_credential_id failed: {exc}") from exc

    def update_passkey_usage(
        self,
        passkey_id: int,
        *,
        sign_count: int,
        last_used_at: datetime,
    ) -> None:
        """Update sign_count and last_used_at after a successful passkey assertion."""
        try:
            self._conn.execute(
                "UPDATE auth_passkeys SET sign_count = ?, last_used_at = ? WHERE id = ?",
                (sign_count, last_used_at.isoformat(), passkey_id),
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"update_passkey_usage failed: {exc}") from exc

    def delete_passkey(self, passkey_id: int, user_id: int) -> bool:
        """Delete a passkey owned by user_id; returns True if deleted."""
        try:
            cur = self._conn.execute(
                "DELETE FROM auth_passkeys WHERE id = ? AND user_id = ?",
                (passkey_id, user_id),
            )
            return int(cur.rowcount) > 0
        except sqlite3.Error as exc:
            raise RepositoryError(f"delete_passkey failed: {exc}") from exc

    def delete_all_passkeys(self, user_id: int) -> int:
        """Delete all passkeys for a user; returns count deleted."""
        try:
            cur = self._conn.execute(
                "DELETE FROM auth_passkeys WHERE user_id = ?",
                (user_id,),
            )
            return int(cur.rowcount)
        except sqlite3.Error as exc:
            raise RepositoryError(f"delete_all_passkeys failed: {exc}") from exc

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
        try:
            self._conn.execute(
                """
                INSERT INTO auth_webauthn_challenges (
                    token_hash, user_id, purpose, challenge_b64, remember_me, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    token_hash,
                    user_id,
                    purpose,
                    challenge_b64,
                    int(remember_me),
                    expires_at.isoformat(),
                ),
            )
            return AuthWebAuthnChallenge(
                token_hash=token_hash,
                user_id=user_id,
                purpose=cast(Any, purpose),
                challenge_b64=challenge_b64,
                remember_me=remember_me,
                expires_at=expires_at,
            )
        except sqlite3.Error as exc:
            raise RepositoryError(f"create_webauthn_challenge failed: {exc}") from exc

    def pop_webauthn_challenge(
        self,
        token_hash: str,
        *,
        purpose: str,
        now: datetime,
    ) -> AuthWebAuthnChallenge | None:
        """Atomically look up and delete a single-use WebAuthn challenge."""
        try:
            row = self._conn.execute(
                "SELECT * FROM auth_webauthn_challenges WHERE token_hash = ? AND purpose = ?",
                (token_hash, purpose),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "DELETE FROM auth_webauthn_challenges WHERE token_hash = ?",
                (token_hash,),
            )
            challenge = _row_to_auth_webauthn_challenge(row)
            if challenge.expires_at <= now:
                return None
            return challenge
        except sqlite3.Error as exc:
            raise RepositoryError(f"pop_webauthn_challenge failed: {exc}") from exc

    def increment_mfa_challenge_attempts(self, token_hash: str) -> int:
        """Increment and return the failed verification attempt count for an MFA challenge."""
        try:
            row = self._conn.execute(
                "UPDATE auth_mfa_challenges SET attempts = attempts + 1 "
                "WHERE token_hash = ? RETURNING attempts",
                (token_hash,),
            ).fetchone()
            return int(row["attempts"]) if row is not None else 0
        except sqlite3.Error as exc:
            raise RepositoryError(f"increment_mfa_challenge_attempts failed: {exc}") from exc

    def get_user_preferences(self, user_id: int) -> UserPreferences | None:
        """Return stored per-user reader preferences, or None if not yet set."""
        try:
            row = self._conn.execute(
                "SELECT * FROM user_preferences WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            return _row_to_user_preferences(row) if row is not None else None
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_user_preferences failed: {exc}") from exc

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
        try:
            preview_val = int(show_article_preview) if show_article_preview is not None else None
            self._conn.execute(
                """
                INSERT INTO user_preferences (
                    user_id, show_article_preview, auto_mark_read_mode,
                    auto_mark_read_delay_seconds, mobile_after_mark_read,
                    share_button_action, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    show_article_preview = excluded.show_article_preview,
                    auto_mark_read_mode = excluded.auto_mark_read_mode,
                    auto_mark_read_delay_seconds = excluded.auto_mark_read_delay_seconds,
                    mobile_after_mark_read = excluded.mobile_after_mark_read,
                    share_button_action = excluded.share_button_action,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    preview_val,
                    auto_mark_read_mode,
                    auto_mark_read_delay_seconds,
                    mobile_after_mark_read,
                    share_button_action,
                    updated_at.isoformat(),
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM user_preferences WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if row is None:
                raise RepositoryError("upsert_user_preferences failed to read back row")
            return _row_to_user_preferences(row)
        except sqlite3.Error as exc:
            raise RepositoryError(f"upsert_user_preferences failed: {exc}") from exc

    def get_daily_input_tokens(self, usage_date: str) -> int:
        """Return total LLM input tokens recorded for usage_date (YYYY-MM-DD)."""
        try:
            row = self._conn.execute(
                "SELECT input_tokens FROM llm_daily_usage WHERE usage_date = ?",
                (usage_date,),
            ).fetchone()
            return int(row["input_tokens"]) if row is not None else 0
        except sqlite3.Error as exc:
            raise RepositoryError(f"get_daily_input_tokens failed: {exc}") from exc

    def add_daily_token_usage(
        self,
        usage_date: str,
        *,
        input_tokens: int,
        output_tokens: int,
        updated_at: datetime,
    ) -> int:
        """Add token usage for usage_date and return the updated daily input_tokens total."""
        try:
            in_tok = max(0, input_tokens)
            out_tok = max(0, output_tokens)
            row = self._conn.execute(
                """
                INSERT INTO llm_daily_usage (usage_date, input_tokens, output_tokens, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(usage_date) DO UPDATE SET
                    input_tokens = input_tokens + excluded.input_tokens,
                    output_tokens = output_tokens + excluded.output_tokens,
                    updated_at = excluded.updated_at
                RETURNING input_tokens
                """,
                (usage_date, in_tok, out_tok, updated_at.isoformat()),
            ).fetchone()
            return int(row["input_tokens"]) if row is not None else in_tok
        except sqlite3.Error as exc:
            raise RepositoryError(f"add_daily_token_usage failed: {exc}") from exc
