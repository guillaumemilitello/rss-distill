ALTER TABLE articles ADD COLUMN compression_input_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE articles ADD COLUMN compression_output_tokens INTEGER NOT NULL DEFAULT 0;
