-- Keep bundle and metadata ordering indexed, plus optional source keys on other records.
CREATE INDEX IF NOT EXISTS catalog_source_fk_sparse ON catalog_records(kind, json_extract(data,'$.source_fk'), from_seq)
  WHERE kind='bundle' OR kind='source_metadata' OR json_extract(data,'$.source_fk') IS NOT NULL;
DROP INDEX IF EXISTS catalog_source_fk;
