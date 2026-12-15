CREATE INDEX IF NOT EXISTS catalog_release_date_sparse ON catalog_records(kind, json_extract(data,'$.published_at'), from_seq)
  WHERE kind='history_release';
DROP INDEX IF EXISTS catalog_release_date;
