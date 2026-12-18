import json

import pytest
from test_cloudflare_catalog import MemoryCloud, catalog
from test_cloudflare_cleanup import add_staging_versions, seed_versions

from scripts import cloudflare_catalog as cloud


def test_sparse_purge_bounds_scan_and_response(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    size = cloud.D1_CLEANUP_SCAN_SIZE
    seed_versions(memory, [(i, 1, 2 if i == size else None) for i in range(5 * size)])
    original = memory.cleanup_query
    reads = []
    steps = 0

    def tick():
        nonlocal steps
        steps += 1000
        return 0

    def measure(sql, params):
        if not sql.startswith("SELECT"):
            return original(sql, params)
        memory.database.set_progress_handler(tick, 1000)
        try:
            result = original(sql, params)
        finally:
            memory.database.set_progress_handler(None, 0)
        reads.append((params[-1], len(result), len(cloud.encode(result))))
        return result

    memory.cleanup_query = measure
    memory.purge_record_versions(2)
    assert memory.sql("SELECT count(*) AS n FROM catalog_records") == [{"n": 5 * size - 1}]
    print("Sparse scan (limit, response rows, bytes):", reads)
    print("Approximate SQLite selection opcodes:", steps)
    assert 0 < steps < 30 * 5 * size
    assert sum(n for _, n, _ in reads) <= 5
    assert sum(length for _, _, length in reads) < 1024
    assert len(reads) < 5 and max(limit for limit, _, _ in reads) <= 4 * size
    memory.database.close()


@pytest.mark.parametrize("failure", [
    "get", "put", "delete", "delete-response", "mandatory", "validation", "put-then-d1",
])
def test_optional_cursor_failure_does_not_block_removal(tmp_path, monkeypatch, failure):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    active = memory.active()
    future = add_staging_versions(memory, active)
    seed_versions(memory, [(i, future, None) for i in range(-8, 0)])
    marker = tmp_path / "internal/cache/source-removals.json"
    marker.write_text('["https://github.com/owner/unpublished"]')
    monkeypatch.setattr(cloud, "D1_CLEANUP_SCAN_SIZE", 4)
    key = active["manifest_key"] + ".purge"
    memory.objects[key] = cloud.encode({"sequence": active["seq"], "cursor": -5})
    obsolete = "objects/" + "a" * 64
    memory.objects[obsolete] = b"obsolete"
    get, put, delete, query = memory.get, memory.put, memory.s3.delete_objects, memory.cleanup_query
    failures = []

    def fail():
        failures.append(failure)
        assert memory.document(active)["source_purge_pending"]
        raise RuntimeError("exhausted")

    def remove(**kwargs):
        keys = [item["Key"] for item in kwargs["Delete"]["Objects"]]
        if failure == "delete-response" and key in keys:
            failures.append(failure)
            return {"Errors": [{"Key": key}]}
        if (failure == "delete" and key in keys) or (failure == "mandatory" and obsolete in keys):
            fail()
        return delete(**kwargs)

    if failure == "get":
        monkeypatch.setattr(memory, "get", lambda k: fail() if k == key else get(k))
    if failure in {"put", "put-then-d1"}:
        monkeypatch.setattr(memory, "put", lambda k, body: fail() if k == key else put(k, body))
    if failure == "put-then-d1":
        def interrupt(sql, args):
            if failures:
                raise RuntimeError("mandatory D1 scan failed")
            return query(sql, args)

        monkeypatch.setattr(memory, "cleanup_query", interrupt)
    if failure == "validation":
        monkeypatch.setattr(
            memory, "cleanup_query",
            lambda sql, args: fail() if sql.startswith("SELECT max(rowid)") else query(sql, args),
        )
    monkeypatch.setattr(memory.s3, "delete_objects", remove)
    if failure in {"mandatory", "validation", "put-then-d1"}:
        expected = "mandatory D1 scan failed" if failure == "put-then-d1" else "exhausted"
        with pytest.raises(RuntimeError, match=expected):
            memory.finish_source_purge(memory.document(active))
        assert memory.document(active)["source_purge_pending"]
        if failure == "put-then-d1":
            assert marker.exists()
    else:
        memory.finish_source_purge(memory.document(active))
        assert not memory.document(active)["source_purge_pending"]
        assert not memory.sql("SELECT 1 FROM catalog_records WHERE from_seq>?", [active["seq"]])
        assert obsolete not in memory.objects and not marker.exists()
    assert failures == [failure]
    memory.database.close()


@pytest.mark.parametrize("reuse", [None, "future", "closed", "boundary"])
def test_publish_resumes_only_completed_pages(tmp_path, monkeypatch, reuse):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    active = memory.active()
    future = add_staging_versions(memory, active)
    seed_versions(memory, [(i, future, None) for i in range(-8, 0)])
    marker = tmp_path / "internal/cache/source-removals.json"
    marker.write_text('["https://github.com/owner/unpublished"]')
    monkeypatch.setattr(cloud, "D1_CLEANUP_SCAN_SIZE", 4)
    monkeypatch.setattr(cloud, "D1_CLEANUP_BATCH_SIZE", 2)
    original = memory.cleanup_query
    writes = []

    def interrupt(sql, params):
        if sql.startswith("DELETE FROM catalog_records"):
            writes.append(json.loads(params[-1]))
            if len(writes) == 4:
                raise RuntimeError("page two interrupted")
        return original(sql, params)

    memory.cleanup_query = interrupt
    with pytest.raises(RuntimeError, match="page two interrupted"):
        memory.publish()
    assert writes == [[-8, -7], [-6, -5], [-4, -3], [-2, -1]]
    assert memory.document(active)["source_purge_pending"]
    key = active["manifest_key"] + ".purge"
    assert json.loads(memory.objects[key])["cursor"] == -5
    # A different runner inherits only D1 and R2, not an in-process cursor.
    resumed = MemoryCloud(tmp_path)
    memory.database.backup(resumed.database)
    resumed.objects.update(memory.objects)
    memory.database.close()
    if reuse == "future":
        seed_versions(resumed, [(-8, future, None)])
    elif reuse == "closed":
        seed_versions(resumed, [(-6, 0, active["seq"])])
    elif reuse == "boundary":
        resumed.sql(
            "UPDATE catalog_records SET rowid=-7, to_seq=? WHERE rowid="
            "(SELECT max(rowid) FROM catalog_records WHERE from_seq<=?)",
            [future, active["seq"]],
        )
    scan = resumed.cleanup_query
    pages = []

    def capture(sql, params):
        if sql.startswith("SELECT rowid"):
            pages.append(params)
        return scan(sql, params)

    resumed.cleanup_query = capture
    resumed.publish()
    assert pages[0] == [active["seq"]] * 3 + ([] if reuse else [-5]) + [4]
    assert not resumed.document(active)["source_purge_pending"]
    assert key not in resumed.objects and not marker.exists()
    assert not resumed.sql(
        "SELECT 1 FROM catalog_records WHERE from_seq>? OR to_seq IS NOT NULL", [active["seq"]]
    )
    resumed.verify_database(active["seq"], resumed.document(active))
    resumed.database.close()
