CREATE INDEX IF NOT EXISTS catalog_latest_sparse ON catalog_records(kind, json_extract(data,'$.is_latest'), from_seq)
  WHERE kind='bundle';
DROP INDEX IF EXISTS catalog_latest;
