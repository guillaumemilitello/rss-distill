ALTER TABLE articles ADD COLUMN read_at TEXT;
CREATE INDEX IF NOT EXISTS idx_articles_feed_read ON articles(feed_id, read_at);

ALTER TABLE feeds ADD COLUMN article_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feeds ADD COLUMN read_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feeds ADD COLUMN unread_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feeds ADD COLUMN extracted_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feeds ADD COLUMN unextracted_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feeds ADD COLUMN compressed_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feeds ADD COLUMN uncompressed_count INTEGER NOT NULL DEFAULT 0;

UPDATE feeds SET
    article_count = COALESCE((SELECT COUNT(*) FROM articles a WHERE a.feed_id = feeds.id), 0),
    read_count = COALESCE((SELECT SUM(CASE WHEN a.read_at IS NOT NULL THEN 1 ELSE 0 END) FROM articles a WHERE a.feed_id = feeds.id), 0),
    unread_count = COALESCE((SELECT SUM(CASE WHEN a.read_at IS NULL THEN 1 ELSE 0 END) FROM articles a WHERE a.feed_id = feeds.id), 0),
    extracted_count = COALESCE((SELECT SUM(CASE WHEN a.extracted_text IS NOT NULL THEN 1 ELSE 0 END) FROM articles a WHERE a.feed_id = feeds.id), 0),
    unextracted_count = COALESCE((SELECT SUM(CASE WHEN a.extracted_text IS NULL THEN 1 ELSE 0 END) FROM articles a WHERE a.feed_id = feeds.id), 0),
    compressed_count = COALESCE((SELECT SUM(CASE WHEN a.compressed_text IS NOT NULL THEN 1 ELSE 0 END) FROM articles a WHERE a.feed_id = feeds.id), 0),
    uncompressed_count = COALESCE((SELECT SUM(CASE WHEN a.compressed_text IS NULL THEN 1 ELSE 0 END) FROM articles a WHERE a.feed_id = feeds.id), 0);
