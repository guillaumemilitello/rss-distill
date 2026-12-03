ALTER TABLE articles ADD COLUMN saved_at TEXT;
CREATE INDEX IF NOT EXISTS idx_articles_saved_at ON articles(saved_at);
