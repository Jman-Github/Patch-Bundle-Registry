-- Limit each migration to one index build on populated databases. Build the
-- replacement first so a timeout cannot leave a lookup without an index.
CREATE INDEX IF NOT EXISTS catalog_url_sparse ON catalog_records(kind, json_extract(data,'$.url'), from_seq)
  WHERE kind='source';
DROP INDEX IF EXISTS catalog_url;
