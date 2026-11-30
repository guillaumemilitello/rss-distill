UPDATE feeds SET
    article_count = COALESCE((SELECT COUNT(*) FROM articles a WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0),
    read_count = COALESCE((SELECT SUM(CASE WHEN a.read_at IS NOT NULL THEN 1 ELSE 0 END) FROM articles a WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0),
    unread_count = COALESCE((SELECT SUM(CASE WHEN a.read_at IS NULL THEN 1 ELSE 0 END) FROM articles a WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0),
    extracted_count = COALESCE((SELECT SUM(CASE WHEN a.extracted_text IS NOT NULL THEN 1 ELSE 0 END) FROM articles a WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0),
    unextracted_count = COALESCE((SELECT SUM(CASE WHEN a.extracted_text IS NULL THEN 1 ELSE 0 END) FROM articles a WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0),
    compressed_count = COALESCE((SELECT SUM(CASE WHEN a.compressed_text IS NOT NULL THEN 1 ELSE 0 END) FROM articles a WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0),
    uncompressed_count = COALESCE((SELECT SUM(CASE WHEN a.compressed_text IS NULL THEN 1 ELSE 0 END) FROM articles a WHERE a.feed_id = feeds.id AND COALESCE(a.ignore_reason, '') != 'blocked'), 0);
