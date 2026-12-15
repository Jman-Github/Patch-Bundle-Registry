"""Measure unnecessary index and object writes without contacting Cloudflare."""

import json
import shutil

import pytest
from test_cloudflare_catalog import MemoryCloud, archive, catalog, release

from scripts import cloudflare_catalog as cloud


def test_patch_links_skip_unrelated_indexes_without_losing_lookups(tmp_path):
    memory = MemoryCloud(tmp_path)
    columns = {
        "catalog_url": ("url", ["source"]),
        "catalog_latest": ("is_latest", ["bundle"]),
        "catalog_source_fk": ("source_fk", ["bundle", "source_metadata"]),
        "catalog_release_date": ("published_at", ["history_release"]),
    }
    info = memory.sql("PRAGMA index_list(catalog_records)")
    indexes = {row["name"]: row["partial"] for row in info}
    for index, (field, kinds) in columns.items():
        assert index not in indexes
        index += "_sparse"
        assert indexes[index], index
        for kind in kinds:
            plan = memory.sql(
                "EXPLAIN QUERY PLAN SELECT record_key FROM catalog_records "  # noqa: S608
                f"WHERE kind=? AND json_extract(data,'$.{field}')=? AND from_seq<=?",
                [kind, 1, 1],
            )
            assert any(index in row["detail"] for row in plan), (kind, plan)


@pytest.mark.parametrize("damage", [False, True])
def test_cold_retry_verifies_staged_objects_before_skipping_put(tmp_path, monkeypatch, damage):
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory = MemoryCloud(tmp_path)
    memory.publish()
    active = memory.active()
    previous = set(memory.objects)
    archive(tmp_path, [release(1, body="Edited notes")])
    memory.fail_insert = True
    with pytest.raises(RuntimeError, match="Interrupted import"):
        memory.publish()
    assert memory.active() == active
    staged = memory.objects.keys() - previous
    manifest, = (key for key in staged if key.startswith("generations/"))
    digest = json.loads(memory.objects[manifest])["refresh_inputs"]
    key = "objects/" + digest
    assert key in staged
    if damage:
        memory.objects[key] = b"damaged"
    shutil.rmtree(tmp_path / "internal/r2-objects")
    del memory._transfers
    writes = []
    put = memory.put

    def record(name, body):
        writes.append(name)
        return put(name, body)

    monkeypatch.setattr(memory, "put", record)
    memory.fail_insert = False
    memory.publish()
    current = memory.active()
    assert current != active
    memory.verify_database(current["seq"], memory.verify_document(memory.document(current)))
    assert writes == ([key] if damage else [])
