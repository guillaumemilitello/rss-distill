ALTER TABLE feeds ADD COLUMN icon_key TEXT;
ALTER TABLE feeds ADD COLUMN icon_checked_at TEXT;

CREATE TABLE IF NOT EXISTS cached_icons (
    icon_key TEXT PRIMARY KEY,
    source_url TEXT,
    content_type TEXT NOT NULL,
    data BLOB NOT NULL,
    size_bytes INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
