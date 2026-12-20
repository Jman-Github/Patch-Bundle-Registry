import hashlib
import json
from unittest.mock import Mock

import pytest
from test_cloudflare_catalog import SOURCE, MemoryCloud, archive, catalog, release
from test_generate_database import db, fixture, snapshot, write

from scripts import (
    app_catalog,
    catalog_records,
    cloudflare_catalog,
    release_assets,
    release_history,
    run_catalog_refresh,
    source_policy,
    validate_database,
)


def test_package_key_evicts_least_recently_used(request):
    cache = db._short_package_key
    cache.cache_clear()
    request.addfinalizer(cache.cache_clear)
    package = {"name": "com.demo"}
    for version in range(256):
        db.package_key(package, str(version))
    db.package_key(package, "0")
    db.package_key(package, "256")
    assert cache.cache_info().currsize == 256
    db.package_key(package, "0")
    assert cache.cache_info().hits == 2
    assert db.package_key(package, "1") == '["com.demo","1"]'
    assert cache.cache_info().misses == 258


def test_refresh_stage_flushes_even_on_failure(monkeypatch):
    emit = Mock()
    monkeypatch.setattr(run_catalog_refresh, "print", emit, raising=False)
    with run_catalog_refresh.refresh_timing("first"):
        pass
    assert emit.call_count == 1 and emit.call_args.kwargs["flush"] is True
    with pytest.raises(RuntimeError), run_catalog_refresh.refresh_timing("last"):
        raise RuntimeError
    assert emit.call_count == 2 and emit.call_args.kwargs["flush"] is True


def test_public_packages_once_per_canonical_patch(tmp_path, monkeypatch):
    fixture(tmp_path)
    packages = Mock(wraps=db.packages_for)
    monkeypatch.setattr(db, "packages_for", packages)
    manifest = db.build_database(tmp_path)
    path, (bundle,) = snapshot(tmp_path, manifest)
    sources = db.read_json(path / "sources.json")
    for source in sources:
        assert source["bundles"] == ([bundle["id"]] if source["id"] == bundle["source_id"] else [])
    assert bundle["packages"] == ["com.video"]
    assert packages.call_count == manifest["counts"]["patches"] == 1


def test_apps_check_icon_once_across_repeated_packages(monkeypatch):
    icon = Mock(wraps=app_catalog.safe_icon)
    monkeypatch.setattr(app_catalog, "safe_icon", icon)
    package = {"name": "com.demo", "versions": ["1"]}
    rows = [{"bundle_id": key, "packages": [package, package]} for key in (1, 1, 2)]
    metadata = {"overrides": {"com.demo": {"icon_url": "https://example.org/icon"}}}
    app, = app_catalog.build_apps(rows, {1, 2}, metadata)
    assert app["metadata_source"] == "manual"
    assert [item["patch_count"] for item in app["bundles"]] == [2, 1]
    icon.assert_called_once_with(app["icon_url"])


@pytest.mark.parametrize("damage", [None, "source", "bundle", "bundles", "packages"])
def test_repeated_postings_still_validate_every_row_and_page(tmp_path, damage, monkeypatch):
    fixture(tmp_path)
    manifest = db.build_database(tmp_path)
    path, _ = snapshot(tmp_path, manifest)
    index = db.read_json(path / "patch-index.json")
    first, = index["pages"]
    second = "patches/00001.json"
    index["pages"].append(second)
    row, = db.read_json(path / first)
    for group in ("bundles", "packages"):
        if damage != group:
            for pages in index[group].values():
                pages.append(second)
    duplicate = row.copy()
    if damage in ("source", "bundle"):
        duplicate[f"{damage}_id"] = "unknown"
        if damage == "bundle":
            index["bundles"]["unknown"] = [second]
    for name, value in ((second, [row, duplicate]), ("patch-index.json", index)):
        data = db.encoded(value)
        (path / name).write_bytes(data)
        manifest["files"][name] = {"bytes": len(data), "sha256": db.digest(data)}
    manifest["counts"]["patches"] = 3
    write(tmp_path / "database/manifest.json", manifest)
    if damage is None:
        checks = []

        class Postings(list):
            def __contains__(self, page):
                checks.append(page)
                return super().__contains__(page)

        def parse(data):
            value = json.loads(data)
            if value == index:
                for group in ("bundles", "packages"):
                    for key, pages in value[group].items():
                        value[group][key] = Postings(pages)
            return value

        monkeypatch.setattr(validate_database, "json", Mock(loads=parse))
        assert validate_database.validate(tmp_path) == manifest
        assert checks == [first, first, second, second]
    else:
        with pytest.raises(AssertionError):
            validate_database.validate(tmp_path)

def test_snapshot_parsed_once_per_file(tmp_path, monkeypatch):
    fixture(tmp_path)
    manifest = db.build_database(tmp_path)
    parser = Mock(wraps=json)
    monkeypatch.setattr(validate_database, "json", parser)
    assert validate_database.validate(tmp_path) == manifest
    assert parser.loads.call_count == 1 + len(manifest["files"])


@pytest.mark.parametrize("damage", ["unlisted", "utf16", "hash", "size", "reference", "extra"])
def test_snapshot_checks_each_file_and_reference(tmp_path, damage):
    fixture(tmp_path)
    manifest = db.build_database(tmp_path)
    path, _ = snapshot(tmp_path, manifest)
    page = db.read_json(path / "patch-index.json")["pages"][0]
    files = manifest["files"]
    error = AssertionError
    if damage == "unlisted":
        del files[page]
    elif damage == "hash":
        files[page]["sha256"] = "0" * 64
    elif damage == "size":
        files[page]["bytes"] += 1
    else:
        if damage == "utf16":
            data = (path / page).read_text(encoding="utf-8").encode("utf-16")
            error = UnicodeError
        elif damage == "reference":
            rows = db.read_json(path / page)
            rows[0]["packages"][0]["name"] = "com.missing"
            data = db.encoded(rows)
            error = (KeyError, AssertionError)
        else:
            page, data, error = "extra.json", b"{", json.JSONDecodeError
        (path / page).write_bytes(data)
        files[page] = {"bytes": len(data), "sha256": db.digest(data)}
    write(tmp_path / "database/manifest.json", manifest)
    with pytest.raises(error):
        validate_database.validate(tmp_path)


def test_channel_normalization_once_per_repository(tmp_path, monkeypatch):
    normalize = Mock(wraps=source_policy.normalize_source)
    monkeypatch.setattr(source_policy, "normalize_source", normalize)
    settings = {"patches": SOURCE, "integration": SOURCE + "-apk"}
    channels = source_policy.source_channels({"demo": settings}, tmp_path)
    assert len(channels) == 3 and normalize.call_count == 2
    assert all(row["integration"] == settings["integration"] for row in channels.values())


def test_signature_classifies_each_asset_once(monkeypatch):
    classify = Mock(wraps=release_assets.asset_extension)
    monkeypatch.setattr(release_assets, "asset_extension", classify)
    download = "https://example.org/demo.jar"
    assets = [download, download + ".asc", "https://example.org/readme.txt"]
    assert release_assets.artifact_signature(download, iter(assets)) == assets[1]
    assert classify.call_count == len(assets)


def test_history_checks_prerelease_once(tmp_path, monkeypatch):
    classify = Mock(wraps=release_history.release_is_prerelease)
    monkeypatch.setattr(release_history, "release_is_prerelease", classify)
    registry = release_history.save_history(tmp_path, {"demo": {"patches": SOURCE}}, {
        SOURCE: [release(1)],
    })
    entry, = registry.values()
    assert entry["prerelease"] is True
    assert classify.call_count == 1


def test_unchanged_oversized_history_stays_indexed_without_upload(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    row = {"id": "release", "changelog": "🌍" * 400_000}
    objects = set()
    monkeypatch.setattr(memory, "transfers", lambda: pytest.fail("unexpected upload"))
    prepared = memory._prepare_row(
        "history_release", row, set(), old=dict(row), record_objects=objects,
    )
    assert prepared is None
    assert objects == {catalog_records.record_hash(row)}


def test_history_original_encoded_once_in_diff_and_rebuild(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloudflare_catalog, "ROOT", tmp_path)
    catalog(tmp_path)
    archive(tmp_path, [release(1, body="Original 🌍 notes\n" * 40000)])
    encode = catalog_records.encode
    tracked = []
    calls = []

    def count(value):
        if any(value is row for row in tracked):
            calls.append(id(value))
        return encode(value)

    original = cloudflare_catalog.filter_records

    def track(*args):
        records = original(*args)
        tracked.extend(row for (kind, _), row in records.items() if kind == "history_release")
        return records

    monkeypatch.setattr(cloudflare_catalog, "filter_records", track)
    monkeypatch.setattr(cloudflare_catalog, "encode", count)
    monkeypatch.setattr(catalog_records, "encode", count)
    memory.publish()
    document = memory.document(memory.active())
    row, = tracked
    assert document["record_objects"] == [hashlib.sha256(encode(row)).hexdigest()]
    assert calls == [id(row)]
    records = memory.read_records(document)
    tracked[:] = [item["data"] for item in records if item["kind"] == "history_release"]
    calls.clear()
    monkeypatch.setattr(memory, "read_records", lambda doc: records)
    memory.rebuild(document, "REBUILD")
    assert calls == [id(tracked[0])]
    memory.verify_database(1, document)
