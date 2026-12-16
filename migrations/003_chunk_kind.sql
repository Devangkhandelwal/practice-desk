-- What a chunk is (clause, table_row, box, party, warning, review) and a key
-- that is equal for near-identical chunks, so search can collapse repeats.
ALTER TABLE chunks ADD COLUMN kind text NOT NULL DEFAULT 'clause';
ALTER TABLE chunks ADD COLUMN dedupe_key text NOT NULL DEFAULT '';
