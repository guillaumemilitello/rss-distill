CREATE TABLE IF NOT EXISTS article_images_v2 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    source_url TEXT NOT NULL,
    alt_text TEXT NOT NULL DEFAULT '',
    width INTEGER,
    height INTEGER,
    content_hash TEXT NOT NULL DEFAULT '',
    phash TEXT NOT NULL DEFAULT '',
    content_type TEXT NOT NULL,
    data BLOB NOT NULL,
    size_bytes INTEGER NOT NULL,
    UNIQUE(article_id, source_url)
);

INSERT INTO article_images_v2 (
    article_id, position, source_url, alt_text, width, height,
    content_hash, phash, content_type, data, size_bytes
)
SELECT
    article_id, 0, source_url, '', NULL, NULL,
    '', '', content_type, data, size_bytes
FROM article_images;

DROP TABLE article_images;
ALTER TABLE article_images_v2 RENAME TO article_images;

CREATE INDEX IF NOT EXISTS idx_article_images_article_pos
    ON article_images(article_id, position, id);
