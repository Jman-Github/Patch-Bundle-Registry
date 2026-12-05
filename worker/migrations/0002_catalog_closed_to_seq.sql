CREATE INDEX IF NOT EXISTS catalog_closed_to_seq
ON catalog_records(to_seq) WHERE to_seq IS NOT NULL;
