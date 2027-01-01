ALTER TABLE articles RENAME COLUMN compressed_text TO distilled_text;
ALTER TABLE articles RENAME COLUMN compressed_at TO distilled_at;
ALTER TABLE articles RENAME COLUMN compression_provider TO distill_provider;
ALTER TABLE articles RENAME COLUMN compression_model TO distill_model;
ALTER TABLE articles RENAME COLUMN compression_input_tokens TO distill_input_tokens;
ALTER TABLE articles RENAME COLUMN compression_output_tokens TO distill_output_tokens;

ALTER TABLE feeds RENAME COLUMN compressed_count TO distilled_count;
ALTER TABLE feeds RENAME COLUMN uncompressed_count TO undistilled_count;
