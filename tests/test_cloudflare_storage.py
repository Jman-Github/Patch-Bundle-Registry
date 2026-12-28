import hashlib
import io
import json
import shutil
import tarfile
import time
from collections import Counter
from threading import Lock

import httpx
import pytest
from test_cloudflare_catalog import SOURCE, MemoryCloud, catalog, release
from test_generate_database import db, fixture
from test_refresh_source_metadata import metadata

from scripts import cloudflare_catalog as cloud
from scripts import cloudflare_storage as storage
from scripts import refresh_app_metadata as apps
from scripts.cloudflare_storage import REFRESH_FILES, BlobCache, pack_refresh, unpack_refresh
from scripts.release_archive import reconcile_archive


def test_trim_stats_once_and_skips_sort_under_budget(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    cache = BlobCache(tmp_path, None, None)
    digest = hashlib.sha256(b"123").hexdigest()
    cache.remember(digest, b"123")
    other = hashlib.sha256(b"456").hexdigest()
    cache.remember(other, b"456")
    stats, comparisons = [], []
    stat = Path.stat

    class Timestamp(float):
        def __lt__(self, other):
            comparisons.append(1)
            return super().__lt__(other)

    def tracked(path, **kwargs):
        if path.suffix == ".blob":
            stats.append(path)
            return SimpleNamespace(
                st_mtime=Timestamp(path == cache.path(other)), st_size=stat(path, **kwargs).st_size
            )
        return stat(path, **kwargs)

    monkeypatch.setattr(Path, "stat", tracked)
    cache.trim(6)
    assert Counter(stats) == Counter([cache.path(digest), cache.path(other)])
    assert not comparisons
    assert cache.metrics["cache_bytes"] == 6
    cache.trim(3)
    assert comparisons
    assert not cache.path(digest).exists()
    assert cache.path(other).exists()


def test_cache_deduplicates_parallel_reads_and_recovers_corruption(tmp_path):
    body = b'{"immutable":true}'
    digest = hashlib.sha256(body).hexdigest()
    calls = []
    cache = BlobCache(tmp_path, lambda key: calls.append(key) or body, lambda *a: None)
    assert cache.parallel(cache.read, [digest] * 30) == [body] * 30
    assert calls == ["objects/" + digest]
    cache.path(digest).write_bytes(b"corrupt")
    assert cache.read(digest) == body
    assert len(calls) == 2
    assert cache.metrics["cache_corruptions"] == 1
    reused = BlobCache(tmp_path, lambda key: pytest.fail("Cache missed"), lambda *a: None)
    assert reused.read(digest) == body
    with pytest.raises(ValueError, match="digest"):
        cache.read("../unsafe")


def test_failed_download_is_retryable_and_fresh_reads_bypass_cache(tmp_path):
    body = b"good"
    digest = hashlib.sha256(body).hexdigest()
    replies = [b"bad", body, b"bad"]
    cache = BlobCache(tmp_path, lambda key: replies.pop(0), lambda *a: None)
    with pytest.raises(ValueError, match="integrity"):
        cache.read(digest)
    assert cache.read(digest) == body
    assert cache.read(digest) == body
    with pytest.raises(ValueError, match="integrity"):
        cache.read(digest, fresh=True)
    assert not replies


def test_transfer_concurrency_is_bounded_and_uploads_are_unique(tmp_path):
    bodies = [str(i).encode() for i in range(50)]
    objects = {hashlib.sha256(body).hexdigest(): body for body in bodies}
    guard = Lock()
    active, peak = 0, 0

    def get(key):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        time.sleep(0.005)
        with guard:
            active -= 1
        return objects[key[8:]]

    uploads = []
    cache = BlobCache(tmp_path / "objects", get, lambda key, body: uploads.append(key), workers=4)
    cache.prefetch(list(objects) * 3)
    assert 1 < peak <= 4
    assert cache.metrics["object_downloads"] == len(objects)
    cache = BlobCache(tmp_path / "uploads", get, lambda key, body: uploads.append(key), workers=4)
    known = set()
    cache.parallel(lambda _: cache.upload(bodies[0], known), range(30))
    assert len(uploads) == 1
    paths = {}
    for i in range(12):
        path = tmp_path / str(i)
        path.write_bytes(bodies[i % 3])
        paths[str(i)] = path
    cache.upload_files(paths, known)
    assert len(uploads) == 3
    assert cache.metrics["duplicate_files_avoided"] == 9
    cache.trim(5)
    assert sum(p.stat().st_size for p in cache.directory.glob("*/*.blob")) <= 5


def test_snapshot_upload_checks_each_read_once(tmp_path, monkeypatch):
    path = tmp_path / "page.json"
    body = b'{"data":1}'
    path.write_bytes(body)
    sha256 = hashlib.sha256
    digest = sha256(body).hexdigest()
    uploads, checks = [], []
    cache = BlobCache(tmp_path / "cache", None, lambda key, data: uploads.append((key, data)))

    def counted(data=b""):
        if data == body:
            checks.append(data)
        return sha256(data)

    monkeypatch.setattr(hashlib, "sha256", counted)
    paths = {"patches/00000.json": path}
    assert cache.upload_files(paths, set()) == {"patches/00000.json": digest}
    assert uploads == [("objects/" + digest, body)]
    assert len(checks) == 2
    assert cache.metrics["snapshot_missing_patches"] == 1

    def replace_before_upload(action, items, operation):
        path.write_bytes(b"changed")
        for item in items:
            action(item)

    monkeypatch.setattr(cache, "parallel", replace_before_upload)
    with pytest.raises(ValueError, match="changed during upload"):
        cache.upload_files(paths, set())
    assert len(uploads) == 1


def test_snapshot_missing_metrics_collapse_duplicates_and_known_digests(tmp_path):
    paths = {}
    uploads = []
    remote_body = b"remote"
    remote_digest = hashlib.sha256(remote_body).hexdigest()
    get_keys = []

    def get(key):
        get_keys.append(key)
        assert key == "objects/" + remote_digest
        return remote_body

    cache = BlobCache(
        tmp_path / "cache", get, lambda key, body: uploads.append((key, body))
    )
    cache.remember(remote_digest, remote_body)
    known_body = b"known"
    known = {hashlib.sha256(known_body).hexdigest()}
    for name, body in [
        ("patches/one.json", b"one"),
        ("patches/two.json", b"one"),
        ("patches/remote.json", remote_body),
        ("search-v2/one.json", b"two"),
        ("search-short/one.json", b"seven"),
        ("search-unicode-v2/one.json", b"eight"),
        ("bundles/one.json", b"three"),
        ("bundles/shared.json", b"one"),
        ("imports/unknown.json", b"five"),
        ("bundle-apps/unknown.json", b"six"),
        ("other/one.json", b"four"),
        ("imports/known.json", known_body),
    ]:
        path = tmp_path / name.replace("/", "_")
        path.write_bytes(body)
        paths[name] = path
    digests = cache.upload_files(paths, known)
    assert len(digests) == len(paths)
    assert cache.metrics["snapshot_missing_patches"] == 2
    assert cache.metrics["snapshot_missing_search"] == 3
    assert cache.metrics["snapshot_missing_bundles"] == 2
    assert cache.metrics["snapshot_missing_imports"] == 1
    assert cache.metrics["snapshot_missing_bundle_apps"] == 1
    assert cache.metrics["snapshot_missing_other"] == 1
    assert get_keys == ["objects/" + remote_digest]
    assert len(uploads) == 8
    assert {k: v for k, v in cache.metrics.items() if k.startswith("snapshot_puts_")} == {
        "snapshot_puts_patches": 1, "snapshot_puts_search": 3, "snapshot_puts_bundles": 1,
        "snapshot_puts_imports": 1, "snapshot_puts_bundle_apps": 1, "snapshot_puts_other": 1,
    }
    assert cache.metrics["duplicate_files_avoided"] == 2
    assert cache.metrics["uploads_avoided"] == 2


def test_snapshot_puts_count_first_group_only_after_success(tmp_path):
    path = tmp_path / "shared.json"
    path.write_bytes(b"shared")
    paths = {"patches/a.json": path, "bundles/b.json": path}
    writes = []

    def put(key, body):
        writes.append(key)
        if len(writes) == 1:
            raise RuntimeError("failed PUT")
        return False  # Successful PUT, but no confirming ETag.

    cache = BlobCache(tmp_path / "cache", None, put)
    known = set()
    with pytest.raises(RuntimeError, match="failed PUT"):
        cache.upload_files(paths, known)
    assert not known and not cache.metrics["snapshot_puts_patches"]
    cache.upload_files(paths, known)
    cache.upload_files(paths, known)
    assert len(writes) == 2 and not cache.confirmed
    assert cache.metrics["snapshot_puts_patches"] == 1
    assert cache.metrics["snapshot_puts_bundles"] == 0


def test_refresh_archive_budget_includes_metadata(monkeypatch):
    entries = {"database/ids.json": b"{}"}
    generation = "a" * 24
    body = pack_refresh(entries, generation)
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        size = sum(member.size for member in archive)
    monkeypatch.setattr(storage, "MAX_REFRESH_BYTES", size, raising=False)
    assert pack_refresh(entries, generation) == body
    assert unpack_refresh(body, generation, set(entries)) == entries
    monkeypatch.setattr(storage, "MAX_REFRESH_BYTES", size - 1)
    with pytest.raises(ValueError, match="byte limit"):
        pack_refresh(entries, generation)
    with pytest.raises(ValueError, match="byte limit"):
        unpack_refresh(body, generation, set(entries))


@pytest.mark.parametrize("compact", [False, True])
def test_large_refresh_restores_verified_snapshot_files(tmp_path, monkeypatch, compact):
    monkeypatch.setenv("CATALOG_COMPACT_GENERATIONS", str(compact).lower())
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    original = memory.refresh_archive

    def limited(document, base, records):
        full = original(document, base, records)
        with tarfile.open(fileobj=io.BytesIO(full), mode="r:gz") as archive:
            # Force even history out of the archive, without allocating gigabytes.
            budget = sum(m.size for m in archive if not m.name.startswith("database/snapshots/"))
        monkeypatch.setattr(storage, "MAX_REFRESH_BYTES", budget, raising=False)
        return original(document, base, records)

    monkeypatch.setattr(memory, "refresh_archive", limited)
    memory.publish()
    document = memory.document(memory.active())
    prefix = "database/" + document["manifest"]["snapshot"] + "/"
    body = memory.verified_blob(document["refresh_inputs"])
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        assert sum(m.size for m in archive) <= storage.MAX_REFRESH_BYTES
    fresh = tmp_path / "restore"
    monkeypatch.setattr(cloud, "ROOT", fresh)
    del memory._transfers
    memory.download_catalog(document, refresh_inputs=True)
    files = cloud.document_files(document)
    for name in REFRESH_FILES:
        assert (fresh / prefix / name).read_bytes() == memory.objects["objects/" + files[name]]
    digest = files["history.json"]
    memory.objects["objects/" + digest] = b"corrupt"
    del memory._transfers
    monkeypatch.setattr(cloud, "ROOT", tmp_path / "broken")
    with pytest.raises(ValueError, match="integrity"):
        memory.download_catalog(document, refresh_inputs=True)
    assert not (cloud.ROOT / "database/manifest.json").exists()


def test_refresh_verification_precedes_d1_staging(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    monkeypatch.setattr(cloud, "pack_refresh", lambda *args, **kwargs: pack_refresh({}, "f" * 24))
    with pytest.raises(ValueError, match="integrity"):
        memory.publish()
    assert not memory.inserts
    assert not memory.sql("SELECT * FROM catalog_generations")
    assert not memory.active()


def test_refresh_archive_is_deterministic_and_generation_bound():
    entries = {"database/ids.json": b'{"source":{}}', "database/manifest.json": b"{}"}
    body = pack_refresh(entries, "a" * 24)
    assert body == pack_refresh(dict(reversed(list(entries.items()))), "a" * 24)
    assert unpack_refresh(body, "a" * 24, set(entries)) == entries
    with pytest.raises(ValueError, match="integrity"):
        unpack_refresh(body, "b" * 24, set(entries))
    with pytest.raises(ValueError, match="Unsafe"):
        unpack_refresh(body, "a" * 24, {"database/ids.json"})


@pytest.mark.parametrize("problem", ["duplicate", "traversal", "symlink", "hash", "json"])
def test_refresh_archive_rejects_malformed_entries(problem):
    entries = {"database/ids.json": b"{}"}
    body = pack_refresh(entries, "a" * 24)
    output = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as source:
        members = [(item, source.extractfile(item).read()) for item in source]
    if problem in ("duplicate", "traversal", "symlink"):
        info = tarfile.TarInfo("../escape.json" if problem == "traversal" else "database/ids.json")
        if problem == "symlink":
            info.type = tarfile.SYMTYPE
            info.linkname = "escape"
        members.append((info, b"{}"))
    else:
        members = [
            (info, b"{invalid" if problem == "json" else b'{"changed":true}')
            if info.name == "database/ids.json"
            else (info, payload)
            for info, payload in members
        ]
    with tarfile.open(fileobj=output, mode="w:gz") as target:
        for info, payload in members:
            info.size = len(payload)
            target.addfile(info, io.BytesIO(payload))
    with pytest.raises(ValueError):
        unpack_refresh(output.getvalue(), "a" * 24, set(entries))


@pytest.mark.parametrize("legacy", [False, True])
def test_fast_restore_rebuilds_catalog_without_generated_shards(tmp_path, monkeypatch, legacy):
    memory = MemoryCloud(tmp_path)
    original = tmp_path / "original"
    monkeypatch.setattr(cloud, "ROOT", original)
    catalog(original)
    metadata = original / "database/repository-metadata.json"
    metadata.write_text('{"repo":{"description":"saved metadata"}}')
    memory.publish()
    document = memory.document(memory.active())
    expected_archive = json.loads((original / "internal/cache/history/archive.json").read_bytes())
    expected_ids = json.loads((original / "database/ids.json").read_bytes())
    fresh = tmp_path / "fresh"
    shutil.copytree(original / "config", fresh / "config")
    monkeypatch.setattr(cloud, "ROOT", fresh)
    del memory._transfers
    if legacy:
        document.pop("refresh_inputs")
        monkeypatch.setattr(memory, "read_records", lambda _: pytest.fail("buffered all records"))
    memory.download_catalog(document, refresh_inputs=True)
    snapshot = fresh / "database" / document["manifest"]["snapshot"]
    assert {p.name for p in snapshot.iterdir()} == set(REFRESH_FILES)
    restored = json.loads((fresh / "internal/cache/history/archive.json").read_bytes())
    assert restored["releases"] == expected_archive["releases"]
    assert restored["sources"] == expected_archive["sources"]
    assert json.loads((fresh / "database/ids.json").read_bytes()) == expected_ids
    if not legacy:
        assert memory.transfers().metrics["object_downloads"] == 2  # IDs and compact archive.
        assert (fresh / "database/repository-metadata.json").read_bytes() == metadata.read_bytes()
    db.restore_catalog_cache(fresh)
    assert list((fresh / "internal/cache/bundles").rglob("*-patches-list.json"))
    inventory = json.loads((fresh / "config/sources.json").read_bytes())
    again = reconcile_archive(
        fresh, inventory, {SOURCE: [release(1)], "https://gitlab.com/team/empty": []}
    )
    assert again["releases"] == expected_archive["releases"]
    rebuilt = db.build_database(fresh)
    assert rebuilt["counts"]["bundles"] == document["manifest"]["counts"]["bundles"]
    assert json.loads((fresh / "database/ids.json").read_bytes()) == expected_ids


def test_fast_restore_rejects_corrupt_archive_before_writing(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    document = memory.document(memory.active())
    before = (tmp_path / "database/manifest.json").read_bytes()
    memory.objects["objects/" + document["refresh_inputs"]] = b"corrupt"
    memory.transfers().path(document["refresh_inputs"]).unlink()
    with pytest.raises(ValueError, match="integrity"):
        memory.download_catalog(document, refresh_inputs=True)
    assert (tmp_path / "database/manifest.json").read_bytes() == before


@pytest.mark.parametrize("changed", ["ids", "snapshot", "manifest"])
def test_fast_restore_checks_archive_against_generation_document(tmp_path, monkeypatch, changed):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    document = memory.document(memory.active())
    entries = memory.refresh_entries(document)
    if changed == "ids":
        name = "database/ids.json"
    elif changed == "manifest":
        name = "database/manifest.json"
    else:
        name = "database/" + document["manifest"]["snapshot"] + "/sources.json"
    entries[name] = b"{}"
    body = pack_refresh(entries, document["manifest"]["generation"])
    digest = hashlib.sha256(body).hexdigest()
    document["refresh_inputs"] = digest
    memory.objects["objects/" + digest] = body
    before = (tmp_path / "database/manifest.json").read_bytes()
    with pytest.raises(ValueError, match=r"integrity|mismatch"):
        memory.download_catalog(document, refresh_inputs=True)
    assert (tmp_path / "database/manifest.json").read_bytes() == before


def test_json_bulk_inserts_preserve_versions_and_are_idempotent(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    data = cloud.encode({"name": 'Quotes " \n \u2603', "items": [1, None]}).decode()
    first = [("app", str(i), 1, data, "first") for i in range(435)]
    memory.insert_rows(first)
    assert memory.inserts == 1
    assert memory.sql("SELECT COUNT(*) AS n FROM catalog_records")[0]["n"] == 435
    assert {row["data"] for row in memory.sql("SELECT data FROM catalog_records")} == {data}
    second = [("app", str(i), 2, data, "second") for i in range(435)]
    memory.insert_rows(second)
    memory.insert_rows(second)  # Retry after a lost successful response.
    versions = Counter(
        (row["from_seq"], row["to_seq"])
        for row in memory.sql("SELECT from_seq,to_seq FROM catalog_records")
    )
    assert versions == {(1, 2): 435, (2, None): 435}


def test_json_bulk_inserts_bound_payload_size_and_handle_large_rows(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    calls = []
    sql = memory.sql

    def record(statement, params=()):
        calls.append((statement, params))
        return sql(statement, params)

    monkeypatch.setattr(memory, "sql", record)
    rows = [
        ("app", str(i), 1, json.dumps({"data": "x" * size}), "hash")
        for i, size in enumerate([180_000] * 5 + [600_000])
    ]
    memory.insert_rows(rows)
    assert len(calls) == 4
    for statement, params in calls:
        if "json_each" in statement:
            assert len(params) == 1
            assert len(params[0].encode()) <= 512_000
        else:
            assert len(params) == 5
    assert memory.sql("SELECT COUNT(*) AS n FROM catalog_records")[0]["n"] == 6


def test_publication_reports_timestamp_only_changes(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    path = tmp_path / "internal/cache/history/archive.json"
    archive = json.loads(path.read_bytes())
    archive["sources"][SOURCE]["checked_at"] = "2030-01-01T00:00:00Z"
    path.write_bytes(cloud.encode(archive))
    memory.publish()
    assert memory.publication_metrics["timestamp_only_changes_by_kind"] == {"history_source": 1}
    memory.report("publish", time.perf_counter())
    report = json.loads((tmp_path / "internal/cache/cloudflare-performance.json").read_bytes())[-1]
    assert report["changed_records_by_kind"]["history_source"] == 1
    assert report["d1_insert_batches"] >= 1


@pytest.mark.parametrize("legacy", [False, True])
def test_fast_restore_preserves_morphe_icon_refresh(tmp_path, monkeypatch, legacy):
    memory = MemoryCloud(tmp_path)
    original = tmp_path / "original"
    monkeypatch.setattr(cloud, "ROOT", original)
    fixture(original)
    inventory = json.loads((original / "config/sources.json").read_bytes())
    reconcile_archive(
        original,
        inventory,
        {
            SOURCE: [release(1)],
            "https://gitlab.com/team/empty": [],
        },
    )
    for path in (original / "internal/cache/bundles").rglob("*-patches-bundle.json"):
        bundle = json.loads(path.read_bytes())
        bundle["bundle_type"] = "Morphe:V1"
        path.write_bytes(cloud.encode(bundle))
    db.build_database(original)
    assert metadata.morphe_sources(original) == {SOURCE.lower()}
    memory.publish()
    document = memory.document(memory.active())
    if legacy:
        document.pop("refresh_inputs")
    fresh = tmp_path / "fresh"
    shutil.copytree(original / "config", fresh / "config")
    monkeypatch.setattr(cloud, "ROOT", fresh)
    del memory._transfers
    memory.download_catalog(document, refresh_inputs=True)
    requests = []

    def handle(request):
        requests.append(request)
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-type": "image/png"})
        return httpx.Response(
            200, json={"name": "demo", "owner": {"login": "owner"}, "default_branch": "main"}
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = metadata.refresh(fresh, client)
    icons = [request for request in requests if request.method == "HEAD"]
    assert len(icons) == 1
    assert result[SOURCE.lower()]["source_metadatum"]["bundle_icon_url"].endswith(
        "/patches-bundle.png"
    )


@pytest.mark.parametrize("legacy", [False, True])
def test_fast_restore_keeps_app_metadata_for_snapshots_without_app_index(
    tmp_path, monkeypatch, legacy
):
    memory = MemoryCloud(tmp_path)
    original = tmp_path / "original"
    monkeypatch.setattr(cloud, "ROOT", original)
    catalog(original)
    manifest_path = original / "database/manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    snapshot = original / "database" / manifest["snapshot"]
    (snapshot / "apps.json").unlink()
    manifest["files"].pop("apps.json")
    digests = {name: row["sha256"] for name, row in manifest["files"].items()}
    digests["history.json"] = hashlib.sha256((snapshot / "history.json").read_bytes()).hexdigest()
    generation = hashlib.sha256(db.encoded(digests)).hexdigest()[:24]
    manifest.update(generation=generation, snapshot="snapshots/" + generation)
    snapshot.rename(original / "database" / manifest["snapshot"])
    manifest_path.write_bytes(db.encoded(manifest))
    stamp = "2030-01-01T00:00:00+00:00"
    metadata = {
        "apps": {"com.video": {"app_name": "Saved app name", "checked_at": stamp}},
        "fdroid": {"checked_at": stamp},
        "izzyondroid": {"checked_at": stamp},
    }
    (original / "database/app-metadata.json").write_bytes(cloud.encode(metadata))
    memory.publish()
    document = memory.document(memory.active())
    if legacy:
        document.pop("refresh_inputs")
    fresh = tmp_path / "fresh"
    shutil.copytree(original / "config", fresh / "config")
    (fresh / "database").mkdir()
    (fresh / "database/app-metadata.json").write_bytes(cloud.encode(metadata))
    monkeypatch.setattr(cloud, "ROOT", fresh)
    del memory._transfers
    memory.download_catalog(document, refresh_inputs=True)
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda request: pytest.fail("Cached app unexpectedly needed a network request")
        )
    ) as client:
        result = apps.refresh(fresh, client)
    assert result["apps"]["com.video"]["app_name"] == "Saved app name"


@pytest.mark.parametrize("omitted", [("packages.json",), ("bundles.json", "packages.json")])
def test_fast_restore_accepts_older_compact_archives(tmp_path, monkeypatch, omitted):
    memory = MemoryCloud(tmp_path)
    original = tmp_path / "original"
    monkeypatch.setattr(cloud, "ROOT", original)
    catalog(original)
    memory.publish()
    document = memory.document(memory.active())
    entries = memory.refresh_entries(document)
    prefix = "database/" + document["manifest"]["snapshot"] + "/"
    for name in omitted:
        entries.pop(prefix + name)
    body = pack_refresh(entries, document["manifest"]["generation"])
    digest = hashlib.sha256(body).hexdigest()
    document["refresh_inputs"] = digest
    memory.objects["objects/" + digest] = body
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    monkeypatch.setattr(cloud, "ROOT", fresh)
    del memory._transfers
    memory.download_catalog(document, refresh_inputs=True)
    for name in omitted:
        payload = (fresh / prefix / name).read_bytes()
        assert hashlib.sha256(payload).hexdigest() == cloud.document_files(document)[name]
    assert memory.transfers().metrics["object_downloads"] == 2 + len(omitted)


@pytest.mark.parametrize("remote_state", ["present", "missing", "corrupt"])
def test_cached_upload_hint_checks_remote_bytes_before_skipping_put(tmp_path, remote_state):
    body = b"immutable object"
    digest = hashlib.sha256(body).hexdigest()
    key = "objects/" + digest
    objects = {} if remote_state == "missing" else {
        key: body if remote_state == "present" else b"corrupt"
    }
    reads, writes = [], []

    def get(name):
        reads.append(name)
        return objects[name]

    def put(name, content):
        writes.append(name)
        objects[name] = content

    cache = BlobCache(tmp_path, get, put)
    # Even a corrupt local hint cannot establish that remote content exists.
    cache.remember(digest, b"untrusted local hint")
    known = set()
    cache.parallel(lambda _: cache.upload(body, known), range(12))
    assert reads == [key]
    assert writes == ([] if remote_state == "present" else [key])
    assert objects[key] == body
    assert cache.read(digest) == body
    assert known == {digest}


def test_new_upload_does_not_probe_r2_without_a_cached_hint(tmp_path):
    writes = []
    cache = BlobCache(
        tmp_path,
        lambda key: pytest.fail("New content should go straight to PUT"),
        lambda key, body: writes.append(body),
    )
    cache.upload(b"new content", set())
    assert writes == [b"new content"]


@pytest.mark.parametrize("write_fails", [False, True])
def test_failed_remote_probe_falls_back_to_upload(tmp_path, write_fails):
    body = b"immutable"
    digest = hashlib.sha256(body).hexdigest()
    known = set()
    calls = []

    def get(key):
        raise RuntimeError("R2 unavailable")

    def put(key, content):
        calls.append(content)
        if write_fails:
            raise RuntimeError("R2 write unavailable")

    cache = BlobCache(tmp_path, get, put)
    cache.remember(digest, body)
    if write_fails:
        with pytest.raises(RuntimeError, match="R2 write unavailable"):
            cache.upload(body, known)
        assert known == set()
    else:
        cache.upload(body, known)
        assert known == {digest}
    assert calls == [body]
