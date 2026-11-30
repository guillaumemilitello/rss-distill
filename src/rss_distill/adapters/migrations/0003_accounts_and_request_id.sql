CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

INSERT OR IGNORE INTO accounts (id, slug, display_name, created_at)
VALUES (1, 'default', 'Default', '2026-01-01T00:00:00+00:00');

ALTER TABLE runs ADD COLUMN account_id INTEGER NOT NULL DEFAULT 1;
ALTER TABLE runs ADD COLUMN request_id TEXT;

ALTER TABLE issues ADD COLUMN account_id INTEGER NOT NULL DEFAULT 1;
ALTER TABLE issues ADD COLUMN request_id TEXT;

CREATE INDEX IF NOT EXISTS idx_runs_account_request
    ON runs(account_id, request_id);

CREATE INDEX IF NOT EXISTS idx_issues_account_request
    ON issues(account_id, request_id);
