ALTER TABLE articles RENAME COLUMN text TO extracted_text;
ALTER TABLE articles ADD COLUMN uuid TEXT NOT NULL DEFAULT '';
ALTER TABLE articles ADD COLUMN rss_text TEXT NOT NULL DEFAULT '';
ALTER TABLE articles ADD COLUMN compressed_text TEXT;
ALTER TABLE articles ADD COLUMN compressed_at TEXT;
ALTER TABLE articles ADD COLUMN compression_provider TEXT;
ALTER TABLE articles ADD COLUMN compression_model TEXT;

UPDATE articles
SET rss_text = CASE WHEN rss_content != '' THEN rss_content ELSE summary END
WHERE rss_text = '';

CREATE INDEX IF NOT EXISTS idx_articles_discovered_at ON articles(discovered_at);
CREATE INDEX IF NOT EXISTS idx_articles_published_at ON articles(published_at);
