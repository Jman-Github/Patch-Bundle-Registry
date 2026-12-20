import copy
import hashlib
import json
import threading
import weakref
from pathlib import Path

import pytest
from test_cloudflare_catalog import MemoryCloud, archive, catalog, release

from scripts import cloudflare_catalog as cloud
from scripts import cloudflare_progress as logging
from scripts.cloudflare_storage import BlobCache


def events(capsys, key="cloudflare_progress"):
    return [
        event[key]
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("{") and key in (event := json.loads(line))
    ]


def test_progress_reports_elapsed_counts_and_failure_without_a_deadline(monkeypatch, capsys):
    clock = [0]
    monkeypatch.setattr(logging.time, "perf_counter", lambda: clock[0])
    with pytest.raises(ValueError, match="interrupted"), logging.Progress("test", 5) as progress:
        clock[0] = 11
        progress.update(2)
        clock[0] = 100_000  # Reporting does not stop long operations.
        progress.update(4)
        raise ValueError("interrupted")
    output = events(capsys)
    assert [row["status"] for row in output] == ["started", "running", "running", "failed"]
    assert output[-1]["completed"] == 4
    assert output[-1]["total"] == 5
    assert output[-1]["elapsed_seconds"] == 100_000


def test_parallel_transfers_preserve_order_despite_out_of_order_completion(tmp_path, capsys):
    cache = BlobCache(tmp_path, None, None, workers=2)
    second = threading.Event()

    def action(index):
        if index == 0:
            assert second.wait(5)
        else:
            second.set()
        return index * 2

    assert cache.parallel(action, [0, 1], operation="ordered") == [0, 2]
    output = events(capsys)
    assert output[-1] == {
        **output[-1],
        "operation": "ordered",
        "status": "completed",
        "completed": 2,
        "total": 2,
    }


def test_parallel_transfer_failure_is_logged_and_propagated(tmp_path, capsys):
    cache = BlobCache(tmp_path, None, None)
    with pytest.raises(ValueError, match="corrupt"):
        cache.parallel(lambda _: (_ for _ in ()).throw(ValueError("corrupt")), [1])
    assert events(capsys)[-1]["status"] == "failed"


def test_known_snapshot_files_are_hashed_once_and_still_checked(tmp_path, monkeypatch):
    body = b'{"unchanged":true}'
    path = tmp_path / "snapshot.json"
    path.write_bytes(body)
    digest = hashlib.sha256(body).hexdigest()
    cache = BlobCache(tmp_path / "cache", None, lambda *args: pytest.fail("Unchanged upload"))
    reads = []
    read = Path.read_bytes

    def counted(target):
        if target == path:
            reads.append(target)
        return read(target)

    monkeypatch.setattr(Path, "read_bytes", counted)
    expected = {"snapshot.json": {"sha256": digest}}
    assert cache.upload_files({"snapshot.json": path}, {digest}, expected=expected) == {
        "snapshot.json": digest
    }
    assert len(reads) == 1
    path.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="Local catalog integrity"):
        cache.upload_files({"snapshot.json": path}, {digest}, expected=expected)


def test_larger_d1_batches_preserve_versions_and_expire_only_selected_keys(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    rows = [("app", str(i), 1, "{}", "first") for i in range(2435)]
    memory.insert_rows(rows)
    assert memory.inserts == 3
    memory.insert_rows([(kind, key, 2, body, "second") for kind, key, _, body, _ in rows])
    assert memory.inserts == 6
    memory.expire_rows(3, [("app", str(i)) for i in range(2100)])
    assert memory.transfers().metrics["d1_expire_batches"] == 3
    assert memory.sql("SELECT COUNT(*) AS n FROM catalog_records WHERE to_seq IS NULL") == [
        {"n": 335}
    ]
    assert memory.sql(
        "SELECT COUNT(*) AS n FROM catalog_records WHERE from_seq=1 AND to_seq=2"
    ) == [{"n": 2435}]


def test_publication_records_phase_timings_and_verifies_before_activation(
    tmp_path, monkeypatch, capsys
):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    sql = memory.sql

    def metered(statement, params=()):
        memory.transfers().add("d1_requests")
        return sql(statement, params)

    monkeypatch.setattr(memory, "sql", metered)
    memory.publish()
    active = memory.active()
    timings = memory.publication_metrics["publication_phases"]
    blocks = next(phase for phase in timings if phase["phase"] == "upload_record_blocks")
    previous = next(phase for phase in timings if phase["phase"] == "read_previous_generation")
    assert previous["metrics"]["d1_requests"] == 2  # Active pointer and generation metadata.
    assert blocks["metrics"].get("d1_requests", 0) == 0
    staging = next(phase for phase in timings if phase["phase"] == "recover_staging")
    assert staging["metrics"].get("d1_requests", 0) == 0
    assert {
        "upload_snapshot",
        "insert_d1_records",
        "verify_new_objects",
        "activate_generation",
    } <= {row["phase"] for row in timings}
    phases = [row["phase"] for row in timings]
    assert phases.index("diff_d1_records") < phases.index("upload_generation_manifest")
    assert all(row["elapsed_seconds"] >= 0 for row in timings)
    capsys.readouterr()
    archive(tmp_path, [release(1, body="New generation")])
    get = memory.get

    def corrupt(key):
        if key.startswith("objects/"):
            return b"corrupt remote content"
        return get(key)

    # Cached old objects remain readable, but new objects must be fetched and verified.
    monkeypatch.setattr(memory, "get", corrupt)
    memory.transfers().get = corrupt
    with pytest.raises(ValueError, match="integrity"):
        memory.publish()
    assert memory.active() == active
    output = events(capsys)
    assert any(
        row["operation"] == "verify_new_objects" and row["status"] == "failed" for row in output
    )
    assert not any(row["operation"] == "activate_generation" for row in output)


def reference_patch_statistics(rows, bundles, locale):
    from scripts.postgres_collation import text_key

    text_key("", locale)
    profile = locale.lower().replace("-", "").replace("_", "").replace(".", "")
    binary_locale = profile in {"c", "posix", "cutf8"}
    records = [
        {
            **row,
            "catalog_id": row["id"],
            "id": row["legacy_id"],
            "bundle_fk": bundles[row["bundle_id"]]["legacy_id"],
        }
        for row in rows
    ]
    columns = [
        "id", "catalog_id", "bundle_fk", "bundle_id", "source_id", "name",
        "description", "metadata_status", "patch_metadata_version", "use", "hidden",
    ]
    result = {
        "count": len(records),
        "distinct": {},
        "nonnull": {},
        "aggregate": {},
        "columns": columns,
        "null_masks": {},
        "text_extrema": {name: {"min": {}, "max": {}} for name in ("C", "en_US.utf8")},
    }
    for row in records:
        mask = sum(1 << index for index, field in enumerate(columns) if row.get(field) is None)
        key = str(mask)
        result["null_masks"][key] = result["null_masks"].get(key, 0) + 1
    for field in columns:
        values = [row[field] for row in records if row.get(field) is not None]
        result["distinct"][field] = len(set(values))
        result["nonnull"][field] = len(values)
        extrema = {}
        if values:
            unique = set(values)
            if all(isinstance(value, str) for value in unique):
                keyed = [(text_key(value), value) for value in unique]
                utf8 = {"min": min(keyed)[1], "max": max(keyed)[1]}
                binary = {"min": min(unique), "max": max(unique)}
                for name, selected in (("C", binary), ("en_US.utf8", utf8)):
                    for op, value in selected.items():
                        result["text_extrema"][name][op][field] = value
                extrema = binary if binary_locale else utf8
            else:
                extrema = {"min": min(unique), "max": max(unique)}
        for op in [
            "min", "max", "sum", "avg", "variance", "var_pop", "var_samp",
            "stddev", "stddev_pop", "stddev_samp",
        ]:
            value = None
            if values:
                if op == "min":
                    value = extrema["min"]
                elif op == "max":
                    value = extrema["max"]
                elif all(isinstance(item, int | float) for item in values):
                    total = sum(values)
                    average = total / len(values)
                    squares = sum((item - average) ** 2 for item in values)
                    sample = op in {"variance", "var_samp", "stddev", "stddev_samp"}
                    variance = (
                        None if sample and len(values) < 2
                        else squares / (len(values) - int(sample))
                    )
                    value = total if op == "sum" else average if op == "avg" else variance
                    if op.startswith("stddev") and variance is not None:
                        import math
                        value = math.sqrt(variance)
            result["aggregate"].setdefault(op, {})[field] = value
    return result


@pytest.mark.parametrize(
    "rows,locale",
    [
        ([], "en_US.utf8"),
        ([{"id": "a:0", "legacy_id": 1, "bundle_id": "b"}], "C"),
        (
            [
                {"id": "b:0", "legacy_id": 1, "bundle_id": "b", "source_id": "s",
                 "name": "Z", "description": "same", "metadata_status": "verified",
                 "patch_metadata_version": 1, "use": True, "hidden": False},
                {"id": "b:1", "legacy_id": 2, "bundle_id": "b", "name": "a",
                 "description": None, "metadata_status": None},
                {"id": "b:2", "legacy_id": 2, "bundle_id": "b", "name": "Å",
                 "description": "same", "metadata_status": "unverified",
                 "patch_metadata_version": 3, "use": False, "hidden": None},
            ],
            "en_US.utf8",
        ),
        (
            [
                {"id": "c:0", "legacy_id": 1, "bundle_id": "b", "name": "0_a",
                 "patch_metadata_version": 2, "use": True, "hidden": False},
                {"id": "c:1", "legacy_id": 2, "bundle_id": "b", "name": "0a",
                 "patch_metadata_version": 4, "use": False, "hidden": True},
            ],
            "C",
        ),
        (
            [
                {"id": "d:0", "legacy_id": 1.5, "bundle_id": "b", "name": "\u03b1",
                 "description": "float", "patch_metadata_version": 1.5, "use": True},
                {"id": "d:1", "legacy_id": 2.25, "bundle_id": "b", "name": "\u03b2",
                 "description": "float", "patch_metadata_version": 2.5, "use": False},
                {"id": "d:2", "legacy_id": 4.0, "bundle_id": "b", "name": "\u03b3",
                 "patch_metadata_version": None},
            ],
            "en_US.utf8",
        ),
    ],
)
def test_patch_statistics_matches_reference_output(rows, locale):
    from scripts import catalog_statistics as stats

    bundles = {"b": {"legacy_id": 7}}
    expected = reference_patch_statistics(copy.deepcopy(rows), copy.deepcopy(bundles), locale)
    assert json.dumps(stats.patch_statistics(iter(rows), bundles, locale), ensure_ascii=False) == (
        json.dumps(expected, ensure_ascii=False)
    )


def test_patch_statistics_release_intermediate_collation_keys(monkeypatch):
    from scripts import catalog_statistics as stats

    class Key(str):
        pass

    class Marker:
        pass

    keys, markers = [], []
    peak_keys = peak_markers = 0

    def sample_markers():
        nonlocal peak_markers
        peak_markers = max(peak_markers, sum(ref() is not None for ref in markers))

    def track(value, *args):
        nonlocal peak_keys
        key = Key(value)
        keys.append(weakref.ref(key))
        peak_keys = max(peak_keys, sum(ref() is not None for ref in keys))
        sample_markers()
        return key

    def rows():
        for i in range(100):
            marker = Marker()
            markers.append(weakref.ref(marker))
            yield {
                "id": f"p{i:03}", "legacy_id": i, "bundle_id": "b",
                "name": f"name {i % 5}", "marker": marker,
            }
            marker = None
            sample_markers()

    monkeypatch.setattr(stats, "text_key", track)
    result = stats.patch_statistics(rows(), {"b": {"legacy_id": 5}})
    assert len(markers) == 100
    assert result["aggregate"]["min"]["catalog_id"] == "p000"
    assert result["aggregate"]["max"]["catalog_id"] == "p099"
    assert result["distinct"]["catalog_id"] == 100
    assert 0 < peak_keys <= 4
    assert peak_markers <= 2


def test_rollback_removes_links_for_skipped_active_patches(tmp_path):
    memory = MemoryCloud(tmp_path)
    source = {"url": "https://example.test", "enabled": True}
    asset = {
        "source_id": "s", "version": "v1", "is_prerelease": False,
        "bundle_type": "ReVanced:v1", "download_url": "https://example.test/a.rvp",
        "provider_digest": "sha256:" + "a" * 64,
    }
    active_bundle = {
        **asset, "metadata_status": "unverified", "file_hash": "b" * 64,
    }
    tip_bundle = {**asset, "metadata_status": "verified", "file_hash": "a" * 64}
    observed_bundle = {
        **asset, "metadata_status": "missing", "file_hash": None,
        "extraction_status": "artifact_download_timeout",
    }
    patch = {"bundle_id": "b", "id": 2, "legacy_id": 2, "name": "Old"}
    link = {"patch_id": "b:0", "patch_fk": 2, "package_fk": 1}
    document = {
        "record_blocks": memory.upload_records([
            {"kind": "source", "key": "s", "data": source},
            {"kind": "bundle", "key": "b", "data": active_bundle},
            {"kind": "patch", "key": "b:0", "data": patch},
            {"kind": "patch_package", "key": "2:1", "data": link},
        ], set()),
        "record_block_encoding": "gzip",
    }
    current = {
        ("bundle", "b"): observed_bundle,
        ("patch", "b:0"): patch,
    }
    skipped = set()
    active, _ = memory.publication_records(
        document, current=current, skipped_patches=skipped
    )
    assert skipped == {"b:0"}
    assert ("patch", "b:0") not in active
    assert ("patch_package", "2:1") in active
    tip = {("source", "s"): source}
    tip["bundle", "b"] = tip_bundle
    retained = cloud.rollback_history(
        current, active, tip, {"https://example.test"}, skipped_patches=skipped
    )
    assert ("bundle", "b") in retained
    assert ("patch_package", "2:1") not in active


@pytest.mark.parametrize("stage", ["previous", "reindex", "history", "rss"])
def test_recovery_bounds_live_inventories(tmp_path, monkeypatch, capsys, stage):
    import sys

    if stage == "rss" and (
        sys.platform != "linux" or not Path("/proc/self/status").is_file()
    ):
        pytest.skip("Recovery RSS checkpoints are emitted when Linux /proc is available")

    from test_generate_database import db, write
    from test_source_cleanup import paired_catalog

    from scripts import generate_database as generator

    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    memory = MemoryCloud(tmp_path)
    paired_catalog(tmp_path)
    memory.publish()
    first = memory.active()
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    for path in folder.glob("*-patches-list.json"):
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        write(proof, {**db.read_json(proof), "status": "runtime_timeout", "patch_list_hash": None})
        path.unlink()
    manifest = db.build_database(tmp_path, restore=False)
    assert manifest["counts"]["patches"] == 1
    capsys.readouterr()

    class Tracked(dict):
        pass

    from contextlib import contextmanager

    old, current, history_refs = [], [], []
    tracked_rows, tracked_ids = [], set()
    recovered_seen = set()
    page_count = 0
    iterate = memory.iter_records
    load = cloud.catalog_records
    rebuild = memory.recovered_snapshot
    indexes = generator.public_indexes
    park = cloud.parked_inventory
    read = Path.read_bytes
    checked = []

    def track_previous(document):
        for item in iterate(document):
            if item["kind"] in ("patch", "patch_package"):
                item["data"] = Tracked(item["data"])
                old.append(weakref.ref(item["data"]))
            yield item

    def track_current(root):
        snapshot, records = load(root)
        for key in records:
            if key[0] in ("patch", "patch_package"):
                records[key] = Tracked(records[key])
                current.append(weakref.ref(records[key]))
        return snapshot, records

    @contextmanager
    def track_parking(records, recovered, patch_aliases, scratch):
        for identity in list(records):
            if identity[0] in ("history_release", "history_source"):
                records[identity] = Tracked(records[identity])
                history_refs.append(weakref.ref(records[identity]))
        with park(records, recovered, patch_aliases, scratch) as working:
            yield working

    def track_indexes(*args, **kwargs):
        nonlocal page_count
        rows = args[3]
        for index, row in enumerate(rows):
            tracked = Tracked(row)
            rows[index] = tracked
            tracked_ids.add(id(tracked))
            tracked_rows.append((weakref.ref(tracked), row.get("bundle_id")))
        files = indexes(*args, **kwargs)
        for name, page in files.items():
            if name.startswith("patches/") and isinstance(page, list):
                page_count += 1
                assert all(id(row) in tracked_ids for row in page), (
                    "Public page did not keep the production row objects"
                )
        checked.append("indexed")
        return files

    def check_history(path):
        if path.name == "history.json" and checked == ["indexed"]:
            if stage == "history":
                assert recovered_seen and tracked_rows and page_count
                live = [bundle for ref, bundle in tracked_rows if ref() is not None]
                assert not live, f"Rows live during history load: {sorted(set(live))}"
            checked.append("history")
        return read(path)

    def check_rebuild(*args, **kwargs):
        assert old and current
        recovered_seen.update(args[3])
        assert history_refs and all(ref() is None for ref in history_refs), (
            "Unrelated history rows live during indexing"
        )
        if stage == "previous":
            assert all(ref() is None for ref in old), "previous inventory live during indexing"
        if stage == "reindex":
            assert all(ref() is None for ref in current), "unrelated rows live during indexing"
        return rebuild(*args, **kwargs)

    monkeypatch.setattr(memory, "iter_records", track_previous)
    monkeypatch.setattr(cloud, "catalog_records", track_current)
    monkeypatch.setattr(cloud, "parked_inventory", track_parking)
    monkeypatch.setattr(generator, "public_indexes", track_indexes)
    monkeypatch.setattr(Path, "read_bytes", check_history)
    monkeypatch.setattr(memory, "recovered_snapshot", check_rebuild)
    memory.publish()
    assert checked == ["indexed", "history"]
    if stage == "rss":
        samples = events(capsys, "cloudflare_memory")
        assert [sample["phase"] for sample in samples] == ["index_recovered_inventory"] * 6
        assert [sample["stage"] for sample in samples] == [
            "before_indexes", "loaded_pages", "writing_indexes",
            "before_history", "writing_history", "restored_records",
        ]
        assert all(sample["rss_kib"] > 0 for sample in samples)
    active = memory.active()
    assert active != first
    document = memory.document(active)
    assert document["patch_indexes_aligned"] and document["manifest"]["counts"]["patches"] == 2
    memory.verify_database(active["seq"], document)
    assert not memory.sql(
        "SELECT 1 FROM catalog_records WHERE kind IN ('patch','patch_package') AND from_seq=?",
        [active["seq"]],
    )


def test_d1_diff_releases_patch_rows_as_writes_accumulate(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    filter_records = cloud.filter_records
    prepare_row = memory._prepare_row
    patches = []

    class TrackedPatch(dict):
        pass

    def track(*args):
        records = filter_records(*args)
        for key, row in records.items():
            if key[0] == "patch":
                records[key] = TrackedPatch(row)
                patches.append(weakref.ref(records[key]))
        return records

    def serialize(kind, row, known, **kwargs):
        if kind == "source":  # Patch writes have already been queued in this generation.
            assert patches and all(ref() is None for ref in patches)
        return prepare_row(kind, row, known, **kwargs)

    monkeypatch.setattr(cloud, "filter_records", track)
    monkeypatch.setattr(memory, "_prepare_row", serialize)
    memory.publish()
    assert memory.active() is not None


@pytest.mark.parametrize("reactivate", [False, True])
def test_reused_generation_releases_records_before_maintenance(tmp_path, monkeypatch, reactivate):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    original = memory.active()
    if reactivate:
        archive(tmp_path, [release(1, body="Updated")])
        memory.publish()
        memory.sql("UPDATE catalog_state SET active_seq=? WHERE id=1", [original["seq"]])

    class TrackedRecords(dict):
        pass

    filter_records = cloud.filter_records
    observed = []

    def track(*args):
        records = TrackedRecords(filter_records(*args))
        observed.append(weakref.ref(records))
        return records

    monkeypatch.setattr(cloud, "filter_records", track)
    method = "verify_document" if reactivate else "finish_publication"
    original_method = getattr(memory, method)
    checked = []

    def check(document, **kwargs):
        assert observed[-1]() is None, "full record map still live during generation reuse"
        if not kwargs.get("metadata_only"):  # Retention also inspects other ready generations.
            checked.append(document["manifest"]["generation"])
        return original_method(document, **kwargs)

    monkeypatch.setattr(memory, method, check)
    memory.publish()
    assert checked == [memory.active()["generation"]]


def test_sparse_cleanup_skips_writes_for_unrelated_pages(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    rows = [("app", str(i), 1, "{}", "first") for i in range(10_001)]
    memory.insert_rows(rows)
    memory.insert_rows([("app", "5000", 2, "{}", "pending")])
    statements = []
    sql = memory.sql

    def record(statement, params=()):
        statements.append(statement)
        return sql(statement, params)

    monkeypatch.setattr(memory, "sql", record)
    memory.cleanup_records("DELETE FROM catalog_records WHERE from_seq=?", [2])
    assert len(statements) == 3  # Two bounded scans and one matching-row delete.
    assert memory.transfers().metrics["d1_cleanup_batches"] == 1
    assert memory.sql("SELECT COUNT(*) AS n FROM catalog_records") == [{"n": 10_001}]
    statements.clear()
    memory.cleanup_records("DELETE FROM catalog_records WHERE from_seq=?", [99])
    assert len(statements) == 2
    assert all(statement.startswith("SELECT") for statement in statements)


def test_workflow_exposes_validation_and_publication_separately_without_step_time_limits():
    workflow = (cloud.ROOT / ".github/workflows/catalog-updater.yml").read_text(encoding="utf-8")
    job = workflow.split("  cloudflare:", 1)[1]
    assert job.index("Validate catalog snapshot") < job.index("Publish catalog atomically")
    assert "python -u scripts/validate_database.py" in job
    assert "python -u -m scripts.cloudflare_catalog publish" in job
    assert "timeout-minutes:" not in job


def test_retention_reports_progress_after_each_bucket_page(tmp_path, monkeypatch, capsys):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    capsys.readouterr()
    clock = [0]
    monkeypatch.setattr(logging.time, "perf_counter", lambda: clock[0])
    keys = list(memory.objects)
    pages = [keys[:2], keys[2:4], keys[4:]]

    class Paginator:
        def paginate(self, **kwargs):
            for page in pages:
                clock[0] += 11
                yield {"Contents": [{"Key": key} for key in page]}

    memory.s3.get_paginator = lambda name: Paginator()
    memory.prune(None, verify=False)
    running = [
        event for event in events(capsys)
        if event["operation"] == "r2_list_retention" and event["status"] == "running"
    ]
    assert [event["objects_scanned"] for event in running] == [2, 4, len(keys)]


def test_sparse_cleanup_bounds_database_work_per_select(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    memory.database.executemany(
        "INSERT INTO catalog_records(kind,record_key,from_seq,data,content_hash)"
        " VALUES('app',?,1,'{}','hash')",
        [(str(index),) for index in range(100_001)],
    )
    memory.database.commit()
    sql = memory.sql
    reads = []

    def bounded(statement, params=()):
        if not statement.startswith("SELECT rowid"):
            return sql(statement, params)
        ticks = 0

        def budget():
            nonlocal ticks
            ticks += 1
            return ticks > 200

        # Bound SQLite work in this test, not production elapsed time.
        # An output LIMIT must not hide a scan of every nonmatching row.
        memory.database.set_progress_handler(budget, 1000)
        try:
            result = sql(statement, params)
        finally:
            memory.database.set_progress_handler(None, 0)
        reads.append(ticks)
        return result

    monkeypatch.setattr(memory, "sql", bounded)
    memory.cleanup_records("DELETE FROM catalog_records WHERE from_seq=?", [99])
    assert len(reads) > 1
    assert memory.transfers().metrics.get("d1_cleanup_batches", 0) == 0
    assert memory.sql("SELECT COUNT(*) AS n FROM catalog_records") == [{"n": 100_001}]
