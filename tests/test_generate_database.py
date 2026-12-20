import importlib.util
import json
from pathlib import Path

import pytest

from scripts.release_history import save_history

SPEC = importlib.util.spec_from_file_location(
    "database_builder", Path(__file__).resolve().parents[1] / "scripts/generate_database.py"
)
db = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(db)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(db.encoded(value))


def fixture(root, verified=True, metadata_schema_version=db.PATCH_METADATA_SCHEMA_VERSION):
    write(
        root / "config/site.json",
        {
            "website": "https://example.test",
            "api": "https://api.example.test",
            "repository": "owner/catalog",
            "data_branch": "bundles",
            "page_size": 2,
        },
    )
    write(
        root / "config/sources.json",
        {
            "demo-latest": {"patches": "https://api.github.com/repos/owner/demo", "latest": True},
            "demo-stable": {"patches": "https://github.com/owner/demo"},
            "empty-dev": {
                "patches": "https://gitlab.com/api/v4/projects/team%2Fempty",
                "prerelease": True,
            },
        },
    )
    folder = root / "internal/cache/bundles/demo-patch-bundles"
    patches = [
        {
            "name": "Hide ads",
            "description": "Remove video ads",
            "use": True,
            "compatiblePackages": {"com.video": ["1.0", "2.0"]},
            "dependencies": [],
            "options": [],
        }
    ]
    for channel in ("latest", "stable"):
        write(
            folder / f"demo-{channel}-patches-bundle.json",
            {
                "version": "v1",
                "download_url": "https://example.test/demo.rvp",
                "description": "Release notes",
                "created_at": "2026-01-01T00:00:00",
            },
        )
        patch_path = folder / f"demo-{channel}-patches-list.json"
        write(
            patch_path,
            {
                "version": "v1",
                "patches": patches,
                "metadata_schema_version": metadata_schema_version,
            },
        )
        if verified:
            write(
                folder / f"demo-{channel}-extraction.json",
                {
                    "status": "verified",
                    "version": "v1",
                    "download_url": "https://example.test/demo.rvp",
                    "file_hash": "a" * 64,
                    "runtime": "app.revanced:patcher:22.0.1",
                    "patch_list_hash": db.digest(patch_path.read_bytes()),
                },
            )
    return folder


def snapshot(root, manifest):
    path = root / "database" / manifest["snapshot"]
    return path, db.read_json(path / "bundles.json")


@pytest.mark.parametrize("family", ["Morphe:V1", "ReVanced:V4", None])
def test_catalog_requires_matching_extraction_family(tmp_path, family):
    folder = fixture(tmp_path)
    for proof in folder.glob("*-extraction.json"):
        write(proof, {**db.read_json(proof), "bundle_type": family})
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    bundle, = bundles
    if family == "Morphe:V1":
        assert bundle["metadata_status"] == "unverified"
        assert bundle["extraction_status"] == "unverified"
        assert bundle["file_hash"] is None
        assert bundle["patch_count"] == 0
        assert bundle["need_patches_update"]
    else:
        assert bundle["metadata_status"] == "verified"
        assert bundle["patch_count"] == 1


@pytest.mark.parametrize("same_hash", [True, False])
def test_history_proof_keeps_discovery_metadata_from_matching_channels(tmp_path, same_hash):
    folder = fixture(tmp_path)
    source = "https://github.com/owner/demo"
    release_url = source + "/releases/tag/v1"
    raw = folder / "demo-stable-patches-bundle.json"
    archived = tmp_path / "internal/cache/history/aaa-patch-bundles/aaa-stable-patches-bundle.json"
    write(archived, db.read_json(raw))
    write(archived.parent.parent / "sources.json", {"aaa-stable": {
        "patches": source, "alias": "demo", "cache_path": archived.relative_to(tmp_path).as_posix(),
    }})
    metadata = db.read_json(folder / "demo-stable-extraction.json")
    if not same_hash:
        metadata.update(file_hash="b" * 64, attempted_at="2026-01-02T00:00:00Z")
    write(archived.with_name("aaa-stable-extraction.json"), metadata)
    archived.with_name("aaa-stable-patches-list.json").write_bytes(
        (folder / "demo-stable-patches-list.json").read_bytes()
    )
    write(tmp_path / "internal/cache/bundles/discovery-status.json", {
        "demo-latest": "upstream_unavailable", "demo-stable": "available",
    })
    write(tmp_path / "internal/cache/bundle-run-metadata.json", {
        "bundles": {"demo-stable": {"patches": {"release_url": release_url}}},
    })
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert bundle["file_hash"] == metadata["file_hash"]
    assert bundle["release_status"] == "available"
    assert bundle["release_url"] == release_url


@pytest.mark.parametrize("stable_available", [True, False])
@pytest.mark.parametrize("has_integrations", [True, False])
def test_available_channel_selects_legacy_integrations(
    tmp_path, has_integrations, stable_available
):
    folder = fixture(tmp_path, verified=False)
    patches = {"version": "v1", "url": "https://example.test/demo.jar"}
    current = {"version": "v2", "url": "https://example.test/v2.apk"}
    stale = {"version": "v1", "url": "https://example.test/v1.apk"}
    write(folder / "demo-stable-patches-bundle.json", {"patches": patches, "integrations": stale})
    latest = {"patches": patches}
    if has_integrations:
        latest["integrations"] = current
    write(folder / "demo-latest-patches-bundle.json", latest)
    write(folder.parent / "discovery-status.json", {
        "demo-latest": "available",
        "demo-stable": "available" if stable_available else "upstream_unavailable",
    })

    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert bundle["release_status"] == "available"
    expected = current if has_integrations else None
    assert bundle["integrations"] == (stale if stable_available else expected)


@pytest.mark.parametrize("channel_status", ["available", "upstream_unavailable", "unverified"])
@pytest.mark.parametrize("new_signature", [None, "https://cdn.test/current.asc"])
def test_publisher_edits_survive_merging_cached_extraction(tmp_path, channel_status, new_signature):
    folder = fixture(tmp_path)
    stable = folder / "demo-stable-patches-bundle.json"
    raw = db.read_json(stable)
    old = {"description": "Old notes", "signature_download_url": "https://cdn.test/old.asc",
           "release_url": "https://example.test/old-release"}
    new = {"description": "Updated notes" if new_signature else "",
           "signature_download_url": new_signature, "release_url": "https://example.test/release"}
    for path in folder.glob("*-patches-bundle.json"):
        write(path, {**raw, **old})
    fresh_channel = channel_status == "available"
    if fresh_channel:
        write(stable, {**raw, **new})
    write(folder.parent / "discovery-status.json", {
        "demo-latest": "upstream_unavailable",
        "demo-stable": channel_status,
    })
    cached_run = {
        "version": raw["version"], "download_url": raw["download_url"],
        "release_url": old["release_url"],
    }
    write(folder.parent.parent / "bundle-run-metadata.json", {
        "bundles": {"demo-latest": {"patches": cached_run}},
    })
    history = tmp_path / "internal/cache/history"
    if channel_status == "unverified":
        write(history / "releases.json", {"https://github.com/owner/demo": {"v1": False}})
    archived = history / "old-patch-bundles/old-stable-patches-bundle.json"
    write(archived, {**raw, **(old if fresh_channel else new)})
    write(history / "sources.json", {"old-stable": {
        "patches": "https://github.com/owner/demo",
        "cache_path": archived.relative_to(tmp_path).as_posix(),
    }})

    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert bundle["metadata_status"] == "verified" and bundle["patch_count"] == 1
    assert bundle["signature_download_url"] == new_signature
    assert bundle["description"] == new["description"]
    assert bundle["release_url"] == new["release_url"]


@pytest.mark.parametrize("checksum", [None, "", "  "])
@pytest.mark.parametrize("previous", [None, "sha256:" + "a" * 64])
def test_blank_history_checksum_keeps_matching_channel_pointers(tmp_path, checksum, previous):
    folder = fixture(tmp_path)
    for path in folder.glob("*-patches-bundle.json"):
        write(path, {**db.read_json(path), "provider_digest": previous})
    raw = db.read_json(folder / "demo-stable-patches-bundle.json")
    source = "https://github.com/owner/demo"
    save_history(tmp_path, db.read_json(tmp_path / "config/sources.json"), {source: [{
        "tag_name": raw["version"], "assets": [{"url": raw["download_url"], "digest": checksum}],
    }]})

    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert bundle["channels"] == ["latest", "stable"]
    assert bundle["metadata_status"] == "verified"


def test_same_url_with_different_inferred_runtimes_keeps_history_selection(tmp_path):
    fixture(tmp_path, verified=False)
    _, first = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    previous, = first
    url = previous["download_url"]
    archived = tmp_path / "internal/cache/history/old-patch-bundles/old-stable-patches-bundle.json"
    write(archived, {"patches": {"version": "v1", "url": url}})
    write(archived.parent.parent / "sources.json", {"old-stable": {
        "patches": "https://github.com/owner/demo", "alias": "demo",
        "cache_path": archived.relative_to(tmp_path).as_posix(),
    }})

    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    selected, = rows
    assert selected["bundle_type"] == "ReVanced:v21"
    assert selected["channels"] == []
    assert selected["id"] == previous["id"]


@pytest.mark.parametrize("suffix", [".json", "-patches.json", "-bundle.json"])
def test_legacy_channel_input_supplies_the_catalog_and_fresh_packages(tmp_path, suffix):
    from scripts.refresh_app_metadata import fresh_packages

    folder = fixture(tmp_path)
    (folder / "demo-latest-patches-bundle.json").unlink()
    raw = folder / "demo-stable-patches-bundle.json"
    raw.rename(folder / ("demo-stable" + suffix))

    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert [(row["channels"], row["metadata_status"]) for row in bundles] == [
        (["stable"], "verified"),
    ]
    assert fresh_packages(tmp_path)["com.video"]["bundle_count"] == 1


def test_snapshot_restore_does_not_shadow_a_newer_legacy_channel(tmp_path):
    folder = fixture(tmp_path)
    db.build_database(tmp_path)
    canonical = folder / "demo-stable-patches-bundle.json"
    current = {**db.read_json(canonical), "version": "v2", "download_url": "https://test/v2.rvp"}
    canonical.unlink()
    write(folder / "demo-stable.json", current)

    _, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    assert not canonical.exists()
    assert [row["version"] for row in bundles if "stable" in row["channels"]] == ["v2"]


@pytest.mark.parametrize("source", ["input", "snapshot", "retained"])
def test_patcher_21_named_options_require_reextraction(tmp_path, source):
    from scripts.catalog_reconciliation import reconcile_retained_records
    from scripts.catalog_records import catalog_records

    folder = fixture(tmp_path)
    for patches in folder.glob("*-patches-list.json"):
        data = db.read_json(patches)
        data["patches"][0]["options"] = [{"name": "versionCode", "type": "kotlin.String"}]
        write(patches, data)
        proof = folder / patches.name.replace("-patches-list", "-extraction")
        write(proof, {
            **db.read_json(proof), "runtime": "app.revanced:revanced-patcher:21.1.0-dev.5",
            "completeness_version": 4 if source == "input" else 5,
            "patch_list_hash": db.digest(patches.read_bytes()),
        })
    manifest = db.build_database(tmp_path, restore=False)
    base = tmp_path / "database" / manifest["snapshot"]
    if source == "retained":
        _, records = catalog_records(tmp_path)
        key, = (key for key in records if key[0] == "bundle")
        assert records[key]["metadata_status"] == "verified"
        records[key]["patch_completeness_version"] = 4
        bundle = reconcile_retained_records(records)[key]
    else:
        if source == "snapshot":
            history = db.read_json(base / "history.json")
            cached, = history.values()
            assert cached["bundle"]["metadata_status"] == "verified"
            cached["bundle"]["patch_completeness_version"] = 4
            write(base / "history.json", history)
            folder.rename(tmp_path / "removed")
            manifest = db.build_database(tmp_path, restore=False)
            base = tmp_path / "database" / manifest["snapshot"]
        bundle, = db.read_json(base / "bundles.json")
        item, = db.read_json(base / "history.json").values()
        assert item["retained_audit_file_hash"] == bundle["file_hash"]
        (tmp_path / "internal").rename(tmp_path / "previous-runner")
        db.restore_catalog_cache(tmp_path)
        proofs = list((tmp_path / "internal/cache").glob("*/*/*-extraction.json"))
        assert len(proofs) == (1 if source == "snapshot" else 3)
        for proof in proofs:
            restored = db.read_json(proof)
            listing = proof.with_name(proof.name.replace("-extraction", "-patches-list"))
            assert not restored["patch_list_hash"]
            assert db.inventory_owner(restored, listing.read_bytes()) == bundle["file_hash"]
    assert bundle["metadata_status"] == "unverified" and bundle["need_patches_update"]
    assert bundle["patch_list_available"]


def test_verified_artifact_deduplicates_channels_and_indexes_packages(tmp_path):
    fixture(tmp_path)
    manifest = db.build_database(tmp_path)
    path, bundles = snapshot(tmp_path, manifest)
    assert len(bundles) == 1
    assert bundles[0]["channels"] == ["latest", "stable"]
    assert bundles[0]["metadata_status"] == "verified"
    assert bundles[0]["extraction_status"] == "verified"
    assert bundles[0]["patcher_runtime"] == "app.revanced:patcher:22.0.1"
    assert not bundles[0]["need_patches_update"]
    index = db.read_json(path / "patch-index.json")
    assert index["packages"]["com.video"] == index["pages"]
    assert db.read_json(path / "patch-package-counts.json")["com.video"] == {
        index["pages"][0]: 1
    }
    assert db.read_json(path / "patch-name-ids.json")["Hide ads"] == [
        db.read_json(path / index["pages"][0])[0]["legacy_id"]
    ]
    assert db.read_json(path / "search-short/1-1.json")["a"] == index["pages"]
    assert db.read_json(path / "search-short/2-1-4.json")["ad"] == index["pages"]
    compact = db.read_json(path / "graphql-bundles.json")
    assert len(compact["rows"]) == len(bundles)
    assert "description" not in compact["columns"]
    descriptions = db.read_json(path / "graphql-bundle-descriptions.json")
    assert descriptions[bundles[0]["id"]] == bundles[0]["description"]
    assert db.read_json(path / "packages.json")[0]["versions"] == ["1.0", "2.0"]
    assert len(db.read_json(path / "availability.json")["missing"]) == 1


@pytest.mark.parametrize("audited", ["latest", "stable"])
def test_cross_runtime_inventory_beats_a_later_single_runtime_proof(tmp_path, audited):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        listing = folder / f"demo-{channel}-patches-list.json"
        proof = folder / f"demo-{channel}-extraction.json"
        if channel == audited:
            data = db.read_json(listing)
            data["patches"].append({**data["patches"][0], "name": "Child"})
            write(listing, data)
        write(proof, {
            **db.read_json(proof), "patch_list_hash": db.digest(listing.read_bytes()),
            "completeness_version": 6 if channel == audited else 5,
            "attempted_at": (
                "2026-01-01T00:00:00Z" if channel == audited else "2026-01-02T00:00:00Z"
            ),
        })
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["metadata_status"] == "verified"
    assert bundle["patch_count"] == 2
    assert bundle["patch_completeness_version"] == 6


@pytest.mark.parametrize("verified_channel", ["latest", "stable"])
def test_duplicate_channels_keep_the_selected_proof_through_restore(tmp_path, verified_channel):
    import shutil

    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        patch_path = folder / f"demo-{channel}-patches-list.json"
        proof_path = folder / f"demo-{channel}-extraction.json"
        write(patch_path, {**db.read_json(patch_path), "patches": []})
        proof = db.read_json(proof_path)
        if channel == verified_channel:
            proof.update(
                completeness_version=2, parser_revision="verified-parser", runtime="test:verified",
                runtime_config_hash="verified-config",
                runtime_attempts=[{"runtime": "test:verified", "status": "verified"}],
                patch_list_hash=db.digest(patch_path.read_bytes()),
                attempted_at="2026-01-01T00:00:00Z",
            )
        else:
            proof.update(
                status="runtime_parsing_failure", patch_list_hash=None, runtime="test:failed",
                parser_revision="failed-parser", runtime_config_hash="failed-config",
                runtime_attempts=[{"runtime": "test:failed", "status": "runtime_parsing_failure"}],
                attempted_at="2026-01-02T00:00:00Z",
            )
        write(proof_path, proof)
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["metadata_status"] == "verified"
    assert not bundle["need_patches_update"]
    assert bundle["patch_refresh_attempted_at"] == "2026-01-02T00:00:00Z"

    shutil.rmtree(tmp_path / "internal/cache")
    db.restore_catalog_cache(tmp_path)
    restored = db.read_json(folder / "demo-stable-extraction.json")
    assert restored["completeness_version"] == 2
    assert restored["parser_revision"] == "verified-parser"
    assert restored["runtime_config_hash"] == "verified-config"
    assert restored["runtime_attempts"] == [{"runtime": "test:verified", "status": "verified"}]
    assert restored["runtime"] == "test:verified"
    patches = folder / "demo-stable-patches-list.json"
    assert restored["patch_list_hash"] == db.digest(patches.read_bytes())


def test_compact_indexes_have_deterministic_nested_key_order(tmp_path):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        patch_path = folder / f"demo-{channel}-patches-list.json"
        payload = db.read_json(patch_path)
        payload["patches"][0]["compatiblePackages"] = {
            "com.zeta": ["1.0"], "com.alpha": ["2.0"]
        }
        write(patch_path, payload)
        extraction_path = folder / f"demo-{channel}-extraction.json"
        extraction = db.read_json(extraction_path)
        extraction["patch_list_hash"] = db.digest(patch_path.read_bytes())
        write(extraction_path, extraction)
    manifest = db.build_database(tmp_path)
    path, _ = snapshot(tmp_path, manifest)
    for name in ("patch-package-counts.json", "patch-name-ids.json",
                 "graphql-bundle-descriptions.json"):
        content = (path / name).read_bytes()
        expected = (json.dumps(json.loads(content), ensure_ascii=False,
                               sort_keys=True, separators=(",", ":")) + "\n").encode()
        assert content == expected


def test_public_indexes_certify_visible_links_without_dropping_historical_records(
    tmp_path, monkeypatch
):
    fixture(tmp_path)
    path, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path))
    sources = {row["id"]: row for row in db.read_json(path / "sources.json")}
    retired = {**bundle, "id": "f" * 24, "legacy_id": 2, "availability": "unavailable"}
    bundles = {row["id"]: row for row in (bundle, retired)}
    template = db.read_json(path / "patches/00000.json")[0]
    rows, ids = [], {"package": {}}
    cases = [
        (retired, {}, ["private"]),
        (bundle, {"loader_excluded": True}, ["excluded", "shared"]),
        (bundle, {"hidden": True}, ["hidden"]),
        (bundle, {}, ["shared", "public"]),
    ]
    for index, (owner, flags, versions) in enumerate(cases, 1):
        package = {"name": "com.video", "versions": versions}
        for version in versions:
            ids["package"].setdefault(db.package_key(package, version), len(ids["package"]) + 1)
        rows.append({
            **template, **flags, "legacy_id": index, "id": f"{owner['id']}:{index}",
            "bundle_id": owner["id"], "packages": [package],
        })
    classified = []
    original = db.is_internal_patch

    def classify(row):
        classified.append(row["legacy_id"])
        return original(row)

    monkeypatch.setattr(db, "is_internal_patch", classify)
    files = db.public_indexes({"page_size": 1}, sources, bundles, rows, ids, {})
    assert classified == [2, 3, 4]
    compact = files["graphql-bundles.json"]
    assert [row[compact["columns"].index("availability")] for row in compact["rows"]] == [
        None, "unavailable"
    ]
    assert [row["availability"] for row in files["app-bundles.json"]] == [None, "unavailable"]
    stats = files["patch-statistics.json"]
    assert stats["public_index_version"] == 1
    assert stats["count"] == 1 and stats["aggregate"]["sum"]["id"] == 4
    assert stats["excluded_package_ids"] == [1, 2, 4]
    assert files["patch-name-ids.json"] == {"Hide ads": [4]}
    assert files["patch-index.json"]["patch_ids"] == {"4": ["patches/00003.json"]}
    assert list(files["patch-package-counts.json"]["com.video"].values()) == [0, 0, 0, 1]
    assert files["packages.json"][0]["versions"] == ["public", "shared"]
    assert files["apps.json"][0]["bundles"][0]["versions"] == ["public", "shared"]
    assert [row["id"] for row in files["package-records.json"]] == [1, 2, 3, 4, 5]
    pages = files["patch-index.json"]["pages"]
    assert [files[page][0]["legacy_id"] for page in pages] == [1, 2, 3, 4]


def test_history_alias_preserves_first_source_and_metadata(tmp_path):
    folder = fixture(tmp_path)
    url = "https://github.com/Owner/Demo"
    archived = "internal/cache/history/aaa-patch-bundles/aaa-stable-patches-bundle.json"
    write(tmp_path / archived, db.read_json(folder / "demo-stable-patches-bundle.json"))
    write(tmp_path / "internal/cache/history/sources.json", {"aaa-stable": {
        "alias": "archived", "patches": url, "cache_path": archived,
    }})
    write(tmp_path / "database/repository-metadata.json", {url.lower(): {
        "source_metadatum": {"repo_stars": 42, "unknown": True},
    }})
    path, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    sources = db.read_json(path / "sources.json")
    source, = (row for row in sources if row["id"] == bundle["source_id"])
    assert source["url"] == url
    assert source["aliases"] == ["archived", "demo"]
    assert source["source_metadatum"]["repo_stars"] == 42
    assert source["source_metadatum"]["owner_name"] == "Owner"
    assert "unknown" not in source["source_metadatum"]

def test_search_matches_reference_for_repeated_and_unicode_text():
    search = {f"{a}-{b}": {} for a in range(16) for b in range(16)}
    short = {}
    expected = {name: {} for name in search}
    expected_short = {}
    for page in ("p1", "p2"):
        for text in ("", "x", "xx", "xxxxx", "i̇東京", "🙂a🙂", "abcabc" * 100):
            db.add_search_text(search, short, text, page)
            for size in (1, 2, 3):
                for pos in range(len(text) - size + 1):
                    gram = text[pos : pos + size]
                    bucket = "-".join(str(ord(c) % 16) for c in gram[:2])
                    target = expected if size == 3 else expected_short
                    key = bucket if size == 3 else f"{size}-{bucket}"
                    pages = target.setdefault(key, {}).setdefault(gram, [])
                    if page not in pages:
                        pages.append(page)
    assert search == expected
    assert short == expected_short


def test_package_key_preserves_fallback_for_large_or_non_string_inputs(request):
    db._short_package_key.cache_clear()
    request.addfinalizer(db._short_package_key.cache_clear)
    cache = db._short_package_key.cache_info()
    assert db._short_package_key.cache_parameters() == {"maxsize": 256, "typed": False}
    for package, version in [
        ({"name": "a" * 257}, "1"),
        ({"name": "a"}, "1" * 129),
        ({"name": 123}, 1),
        ({"name": "a"}, 123),
        ({"name": ["a"]}, {"version": 1}),
    ]:
        assert db.package_key(package, version) == json.dumps(
            [package["name"], version], separators=(",", ":")
        )
    assert db._short_package_key.cache_info() == cache
    boundaries = [("a" * 256, "1"), ("a", "v" * 128), ("a", None)]
    for name, version in boundaries:
        assert db.package_key({"name": name}, version) == json.dumps(
            [name, version], separators=(",", ":")
        )
    assert db._short_package_key.cache_info().misses == cache.misses + 3
    for name, version in boundaries:
        db.package_key({"name": name}, version)
    info = db._short_package_key.cache_info()
    assert (info.misses, info.hits) == (cache.misses + 3, cache.hits + 3)
    assert info.currsize == 3
    assert db.package_key({"name": "com.video.cache-check"}, "9.9") == json.dumps(
        ["com.video.cache-check", "9.9"], separators=(",", ":")
    )
    assert db._short_package_key.cache_info().misses == cache.misses + 4


def test_ascii_only_rows_stay_out_of_unicode_search_indexes(tmp_path):
    fixture(tmp_path)
    path, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path))
    sources = {row["id"]: row for row in db.read_json(path / "sources.json")}
    template = db.read_json(path / "patches/00000.json")[0]
    rows = [
        {
            **template, "name": "qqq", "description": "ascii only",
            "packages": [], "legacy_id": 1, "id": "1",
        },
        {
            **template, "name": "東京", "description": "unicode",
            "packages": [], "legacy_id": 2, "id": "2",
        },
    ]
    files = db.public_indexes({"page_size": 1}, sources, {bundle["id"]: bundle}, rows, {}, {})
    unicode_postings = {}
    for name, value in files.items():
        if name.startswith("search-unicode-"):
            unicode_postings.update(value)
    assert files["search-v2/1-1.json"]["qqq"] == ["patches/00000.json"]
    assert "qqq" not in unicode_postings
    assert any("東京" in term for term in unicode_postings)


def test_search_text_dedup_has_bounded_length_and_page_entry_limits(tmp_path, monkeypatch):
    fixture(tmp_path)
    path, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path))
    sources = {row["id"]: row for row in db.read_json(path / "sources.json")}
    template = db.read_json(path / "patches/00000.json")[0]
    calls = []
    original = db.add_search_text

    def record(search, short_search, text, page):
        calls.append((text, page))
        original(search, short_search, text, page)

    monkeypatch.setattr(db, "add_search_text", record)
    short = "a" * 511
    long = "b" * 512
    rows = [
        {**template, "name": short, "description": "", "packages": [], "legacy_id": i, "id": str(i)}
        for i in (1, 2)
    ] + [
        {**template, "name": long, "description": "", "packages": [], "legacy_id": i, "id": str(i)}
        for i in (3, 4)
    ]
    db.public_indexes({"page_size": 10}, sources, {bundle["id"]: bundle}, rows, {}, {})
    assert [text for text, _ in calls].count(short + " ") == 1
    assert [text for text, _ in calls].count(long + " ") == 2

    calls.clear()
    rows = [
        {**template, "name": f"t{i:03}", "description": "", "packages": [],
         "legacy_id": i + 1, "id": str(i + 1)}
        for i in range(128)
    ] + [
        {**template, "name": "late", "description": "", "packages": [],
         "legacy_id": 129, "id": "129"},
        {**template, "name": "late", "description": "", "packages": [],
         "legacy_id": 130, "id": "130"},
        {**template, "name": "t000", "description": "", "packages": [],
         "legacy_id": 131, "id": "131"},
        {**template, "name": "t127", "description": "", "packages": [],
         "legacy_id": 132, "id": "132"},
    ]
    db.public_indexes({"page_size": 200}, sources, {bundle["id"]: bundle}, rows, {}, {})
    texts = [text for text, _ in calls]
    assert texts.count("late ") == 2
    assert texts.count("t000 ") == 1
    assert texts.count("t127 ") == 1


def test_repeated_search_text_is_indexed_once_per_page(tmp_path, monkeypatch):
    fixture(tmp_path)
    path, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path))
    sources = {row["id"]: row for row in db.read_json(path / "sources.json")}
    template = db.read_json(path / "patches/00000.json")[0]
    package = {"name": "com.video", "versions": ["1.0"]}
    rows = [
        {**template, "name": "東京 ABC", "packages": [package], "legacy_id": i, "id": str(i)}
        for i in range(1, 5)
    ]
    ids = {"package": {db.package_key(package, "1.0"): 1}}
    calls = []
    original = db.add_search_text

    def record(search, short_search, text, page):
        calls.append(page)
        original(search, short_search, text, page)

    monkeypatch.setattr(db, "add_search_text", record)
    files = db.public_indexes({"page_size": 2}, sources, {bundle["id"]: bundle}, rows, ids, {})
    pages = files["patch-index.json"]["pages"]
    assert len(pages) == 2
    assert calls == pages + pages  # Python and JavaScript case mappings remain independent.
    assert files["search-v2/1-2.json"]["abc"] == pages
    assert files["search-unicode-v2/1-2.json"]["abc"] == pages
    assert files["search-short/2-1-2.json"]["ab"] == pages
    assert files["patch-name-ids.json"]["東京 ABC"] == [1, 2, 3, 4]
    assert list(files["patch-package-counts.json"]["com.video"].values()) == [2, 2]
    assert files["package-records.json"][0]["id"] == 1
    assert files["patch-statistics.json"]["count"] == 4


def test_page_text_dedupe_preserves_full_public_index_output(tmp_path, monkeypatch):
    fixture(tmp_path)
    path, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path))
    sources = {row["id"]: row for row in db.read_json(path / "sources.json")}
    template = db.read_json(path / "patches/00000.json")[0]
    rows = [
        {
            **template, "name": "東京 ABC", "description": "repeat", "packages": [],
            "legacy_id": i, "id": str(i),
        }
        for i in range(1, 5)
    ]
    baseline = db.public_indexes(
        {"page_size": 2}, sources, {bundle["id"]: bundle}, [dict(row) for row in rows], {}, {}
    )
    monkeypatch.setattr(db, "_DEDUP_TEXT_LIMIT", -1)
    unoptimized = db.public_indexes(
        {"page_size": 2}, sources, {bundle["id"]: bundle}, [dict(row) for row in rows], {}, {}
    )
    assert baseline == unoptimized


def test_search_postings_exclude_disabled_source_history(tmp_path):
    fixture(tmp_path)
    db.build_database(tmp_path)
    inventory_path = tmp_path / "config/sources.json"
    inventory = db.read_json(inventory_path)
    for key in ("demo-latest", "demo-stable"):
        inventory[key]["disabled"] = True
    write(inventory_path, inventory)
    path, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    assert bundles and all(bundle["source_id"] for bundle in bundles)
    assert db.read_json(path / "patch-index.json")["pages"]
    assert db.read_json(path / "changelogs.json")["rows"] == []
    assert "ads" not in db.read_json(path / "search-v2/1-4.json")
    assert not (path / "search-short/1-1.json").exists()
    assert not (path / "search-short/2-1-4.json").exists()


def test_page_postings_do_not_keep_a_set_per_search_term(tmp_path, monkeypatch):
    import weakref

    folder = fixture(tmp_path)
    for path in folder.glob("*-patches-list.json"):
        payload = db.read_json(path)
        original, = payload["patches"]
        payload["patches"] = [
            {**original, "name": f"café café {index}"} for index in range(5)
        ]
        write(path, payload)
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        write(proof, {**db.read_json(proof), "patch_list_hash": db.digest(path.read_bytes())})

    live = weakref.WeakValueDictionary()
    peak = 0

    class PostingSet(set):
        def add(self, value):
            nonlocal peak
            if isinstance(value, str) and value.startswith("patches/"):
                live[id(self)] = self
                peak = max(peak, len(live))
            super().add(value)

    monkeypatch.setattr(db, "set", PostingSet, raising=False)
    root, _ = snapshot(tmp_path, db.build_database(tmp_path))
    pages = [f"patches/{i:05d}.json" for i in range(3)]
    for prefix in ("search", "search-unicode"):
        assert db.read_json(root / f"{prefix}-v2/3-1.json")["caf"] == pages
        assert db.read_json(root / f"{prefix}-short/1-9.json")["é"] == pages
        assert db.read_json(root / f"{prefix}-short/2-3-1.json")["ca"] == pages
    index = db.read_json(root / "patch-index.json")
    assert index["packages"]["com.video"] == pages
    assert list(index["bundles"].values()) == [pages]
    assert peak <= 2  # At most the one package and one bundle, not every search term.


def test_unicode_search_postings_track_only_public_patches(tmp_path):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        patch_path = folder / f"demo-{channel}-patches-list.json"
        payload = db.read_json(patch_path)
        payload["patches"][0]["name"] = "café"
        write(patch_path, payload)
        extraction_path = folder / f"demo-{channel}-extraction.json"
        extraction = db.read_json(extraction_path)
        extraction["patch_list_hash"] = db.digest(patch_path.read_bytes())
        write(extraction_path, extraction)
    first = db.build_database(tmp_path)
    path, _ = snapshot(tmp_path, first)
    pages = db.read_json(path / "patch-index.json")["pages"]
    assert db.read_json(path / "search-unicode-v2/3-1.json")["caf"] == pages
    assert db.read_json(path / "search-unicode-v2/1-6.json")["afé"] == pages
    assert db.read_json(path / "search-unicode-short/1-9.json")["é"] == pages
    assert not (path / "search-unicode-text.json").exists()
    assert db.build_database(tmp_path) == first
    inventory_path = tmp_path / "config/sources.json"
    inventory = db.read_json(inventory_path)
    for name in ("demo-latest", "demo-stable"):
        inventory[name]["disabled"] = True
    write(inventory_path, inventory)
    path, _ = snapshot(tmp_path, db.build_database(tmp_path))
    assert db.read_json(path / "search-unicode-v2/3-1.json") == {}
    assert not (path / "search-unicode-short/1-9.json").exists()


def test_unicode_postings_do_not_copy_long_patch_descriptions(tmp_path):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        patch_path = folder / f"demo-{channel}-patches-list.json"
        payload = db.read_json(patch_path)
        payload["patches"][0]["description"] = "é" * 20_000
        write(patch_path, payload)
        extraction_path = folder / f"demo-{channel}-extraction.json"
        extraction = db.read_json(extraction_path)
        extraction["patch_list_hash"] = db.digest(patch_path.read_bytes())
        write(extraction_path, extraction)
    path, _ = snapshot(tmp_path, db.build_database(tmp_path))
    unicode_files = list((path / "search-unicode-v2").glob("*.json"))
    unicode_files.extend((path / "search-unicode-short").glob("*.json"))
    assert unicode_files
    assert sum(item.stat().st_size for item in unicode_files) < 20_000
    assert "ééé" in db.read_json(path / "search-unicode-v2/9-9.json")


def test_staged_snapshot_preserves_exact_bytes_and_repairs_same_generation(tmp_path):
    row = {"z": "caf\u00e9", "a": [1, 2]}
    files = dict.fromkeys(("history.json", "bundles.json", "search-v2/0-0.json"), row)
    expected = {
        "history.json": db.encoded(row, sort_keys=False),
        "bundles.json": db.encoded(row),
        "search-v2/0-0.json": '{"a":[1,2],"z":"caf\u00e9"}\n'.encode(),
    }
    generation, metadata = db.write_snapshot(tmp_path, files)
    assert generation == db.digest(db.encoded({k: db.digest(v) for k, v in expected.items()}))[:24]
    assert metadata == {
        k: {"sha256": db.digest(v), "bytes": len(v)} for k, v in expected.items()
        if k != "history.json"
    }
    target = tmp_path / "snapshots" / generation
    for name, body in expected.items():
        assert (target / name).read_bytes() == body
    (target / "bundles.json").write_bytes(b"x" * len(expected["bundles.json"]))
    (target / "history.json").unlink()
    assert db.write_snapshot(tmp_path, files) == (generation, metadata)
    assert all((target / name).read_bytes() == body for name, body in expected.items())


def test_failed_snapshot_staging_preserves_previous_generation(tmp_path):
    generation, _ = db.write_snapshot(tmp_path, {"history.json": {"version": 1}})
    snapshots = tmp_path / "snapshots"
    previous = snapshots / generation
    history = (previous / "history.json").read_bytes()
    with pytest.raises(TypeError, match="JSON serializable"):
        db.write_snapshot(tmp_path, {"history.json": {"version": 2}, "bad.json": object()})
    assert list(snapshots.iterdir()) == [previous]
    assert (previous / "history.json").read_bytes() == history


@pytest.mark.parametrize("redirect_file", [False, True], ids=["generation", "file"])
def test_snapshot_repair_requires_exact_destination(tmp_path, monkeypatch, redirect_file):
    files = {"history.json": {}, "shards/one.json": [1]}
    generation, _ = db.write_snapshot(tmp_path, files)
    target = (tmp_path / "snapshots" / generation).resolve()
    checked = target / "shards/one.json" if redirect_file else target
    original = Path.resolve

    # Model a redirected destination without requiring junction or symlink privileges.
    def resolve(path, *args, **kwargs):
        if path == checked:
            return checked.with_name("other")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(ValueError, match="different destination"):
        db.write_snapshot(tmp_path, files)


def test_generation_is_deterministic_and_old_snapshots_survive(tmp_path):
    folder = fixture(tmp_path)
    first = db.build_database(tmp_path)
    assert db.build_database(tmp_path) == first
    raw = db.read_json(folder / "demo-latest-patches-bundle.json")
    raw.update(version="v2", download_url="https://example.test/v2.rvp")
    write(folder / "demo-latest-patches-bundle.json", raw)
    second = db.build_database(tmp_path)
    assert second["generation"] != first["generation"]
    assert (tmp_path / "database" / first["snapshot"] / "bundles.json").is_file()
    _, bundles = snapshot(tmp_path, second)
    stale = next(b for b in bundles if b["version"] == "v2")
    assert stale["metadata_status"] == "stale" and stale["patch_count"] == 0
    assert stale["file_hash"] is None
    assert stale["patcher_runtime"] is None
    assert stale["extraction_status"] == "unverified"


def test_replaced_artifact_does_not_inherit_previous_extraction(tmp_path):
    folder = fixture(tmp_path)
    raw_path = folder / "demo-latest-patches-bundle.json"
    raw = db.read_json(raw_path)
    raw["download_url"] = "https://example.test/replaced.rvp"
    write(raw_path, raw)
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    replaced = next(b for b in bundles if b["download_url"] == raw["download_url"])
    assert replaced["metadata_status"] == "unverified"
    assert replaced["file_hash"] is None
    assert replaced["patcher_runtime"] is None
    assert replaced["extraction_status"] == "unverified"


def test_same_version_artifact_failure_revokes_freshness(tmp_path):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-extraction.json"
        record = db.read_json(path)
        record["status"] = "runtime_parsing_failure"
        write(path, record)
    manifest = db.build_database(tmp_path)
    path, bundles = snapshot(tmp_path, manifest)
    assert bundles[0]["metadata_status"] == "unverified"
    assert bundles[0]["need_patches_update"]
    assert db.read_json(path / "patches/00000.json")[0]["metadata_status"] == "unverified"


def test_atomic_patch_replacement_cannot_verify_metadata_from_another_binary(tmp_path, monkeypatch):
    folder = fixture(tmp_path)
    (folder / "demo-stable-patches-bundle.json").unlink()
    patches = folder / "demo-latest-patches-list.json"
    proof = folder / "demo-latest-extraction.json"
    updated = db.read_json(patches)
    updated["patches"][0]["name"] = "Replacement patch"
    data = db.encoded(updated)
    replacement = {
        **db.read_json(proof), "file_hash": "b" * 64, "patch_list_hash": db.digest(data),
    }
    original_read = db.read_json
    swapped = False

    def read(path, default=None):
        nonlocal swapped
        if path == proof and not swapped:
            db.atomic_write(patches, data)
            db.atomic_write(proof, db.encoded(replacement))
            swapped = True
        return original_read(path, default)

    monkeypatch.setattr(db, "read_json", read)
    directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert swapped and bundle["file_hash"] == replacement["file_hash"]
    if bundle["metadata_status"] == "verified":
        item = original_read(directory / "history.json")[bundle["id"]]
        assert item["patches"][0]["name"] == "Replacement patch"
    else:
        assert bundle["need_patches_update"]


def test_patch_list_digest_mismatch_cannot_be_verified(tmp_path):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-patches-list.json"
        patches = db.read_json(path)
        patches["patches"][0]["description"] = "Changed independently"
        write(path, patches)
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    assert bundles[0]["metadata_status"] == "unverified"


def test_inventory_is_authoritative_and_orphans_are_not_exposed(tmp_path):
    folder = fixture(tmp_path)
    write(
        folder / "orphan-latest-patches-bundle.json",
        {"version": "v42", "download_url": "https://example.test/orphan.rvp"},
    )
    db.build_database(tmp_path)
    write(
        tmp_path / "config/sources.json",
        {
            "empty-dev": {
                "patches": "https://gitlab.com/api/v4/projects/team%2Fempty",
                "prerelease": True,
            }
        },
    )
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    assert bundles == []


def test_discovery_no_release_does_not_expose_old_file_as_current(tmp_path):
    fixture(tmp_path)
    write(
        tmp_path / "internal/cache/bundles/discovery-status.json",
        {"demo-latest": "no_matching_release", "demo-stable": "no_matching_release"},
    )
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    assert bundles == []


def test_old_lists_are_explicitly_unverified(tmp_path):
    fixture(tmp_path, verified=False)
    path, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    assert bundles[0]["metadata_status"] == "unverified"
    assert bundles[0]["file_hash"] is None
    assert db.read_json(path / "patches/00000.json")[0]["metadata_status"] == "unverified"


def test_gitlab_nested_group_and_api_urls():
    assert db.normalize_source("https://gitlab.com/api/v4/projects/group%2Fteam%2Frepo") == (
        "https://gitlab.com/group/team/repo"
    )
    assert db.normalize_source("github.com/Owner/Repo.git/") == "https://github.com/Owner/Repo"


def test_package_links_distinguish_missing_null_and_unusable_versions():
    packages = [
        {"name": "Example", "packageName": "com.any", "versions": None, "targets": []},
        {"name": "com.target", "targets": [{"version": "2.0"}]},
        {"name": "com.no.targets", "targets": None},
        {"name": "com.invalid.targets", "targets": {"version": "2.0"}},
        {"name": "com.blank.target", "targets": [{"version": "  "}]},
        {"name": "com.fallback", "packageName": {}, "versions": [1, False]},
        {"name": "com.invalid", "versions": [{"bad": True}]},
        {"name": "com.empty", "versions": []},
        "com.bare",
    ]
    assert db.packages_for({"compatiblePackages": packages}) == [
        {"name": "com.any", "versions": []},
        {"name": "com.target", "versions": ["2.0"]},
        {"name": "com.fallback", "versions": ["1"]},
        {"name": "com.bare", "versions": []},
    ]
    assert db.packages_for({"compatiblePackages": {"com.invalid": [None, True]}}) == []


@pytest.mark.parametrize("compatibility", [
    False, 42, "com.example", [{"name": {}}, None],
    {"com.example": False}, {"com.example": [True, "1.0"]}, {"com.example": 42},
    [{"name": "com.example", "versions": [True]}], [{"name": "com.example"}, None],
    [{"packageName": "com.example"}], ["com.example"],
])
def test_catalog_rejects_malformed_cached_compatibility(tmp_path, compatibility):
    folder = fixture(tmp_path)
    for path in folder.glob("*-patches-list.json"):
        data = db.read_json(path)
        data["patches"][0]["compatiblePackages"] = compatibility
        write(path, data)
        proof = path.with_name(path.name.replace("-patches-list.json", "-extraction.json"))
        write(proof, {**db.read_json(proof), "patch_list_hash": db.digest(path.read_bytes())})
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["need_patches_update"]
    assert bundle["patch_count"] == 0


def test_malformed_compatibility_does_not_break_unrelated_records():
    assert db.packages_for({"compatiblePackages": 42}) == []
    assert db.packages_for({"compatiblePackages": {"com.video": "1.0"}}) == [
        {"name": "com.video", "versions": ["1.0"]}
    ]
    assert db.packages_for(
        {"compatiblePackages": [{"name": "com.video", "targets": [None, {"version": "2.0"}]}]}
    ) == [{"name": "com.video", "versions": ["2.0"]}]


@pytest.mark.parametrize(("field", "bad"), [("file_hash", "truncated"), ("runtime", ["invalid"])])
def test_incomplete_extraction_evidence_cannot_verify_metadata(tmp_path, field, bad):
    folder = fixture(tmp_path)
    for proof in folder.glob("*-extraction.json"):
        write(proof, {**db.read_json(proof), field: bad})
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["metadata_status"] == "unverified"
    assert bundle["need_patches_update"]
    assert bundle["patch_count"] == 0
    if field == "runtime":
        assert bundle["patcher_runtime"] is None


@pytest.mark.parametrize("fresh_channel", [False, True])
def test_opaque_revision_cannot_use_another_revisions_file_hash(tmp_path, fresh_channel):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        raw = folder / f"demo-{channel}-patches-bundle.json"
        write(raw, {**db.read_json(raw), "provider_digest": "new-revision"})
        proof = folder / f"demo-{channel}-extraction.json"
        fresh = fresh_channel and channel == "stable"
        write(proof, {
            **db.read_json(proof),
            "file_hash": ("b" if fresh else "a") * 64,
            "provider_digest": "new-revision" if fresh else "old-revision",
            "attempted_at": "2026-01-01T00:00:00Z" if fresh else "2026-01-02T00:00:00Z",
        })

    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["file_hash"] == ("b" * 64 if fresh_channel else None)
    assert bundle["metadata_status"] == ("verified" if fresh_channel else "unverified")


def test_malformed_binary_hash_cannot_displace_verified_channel(tmp_path):
    folder = fixture(tmp_path)
    latest = folder / "demo-latest-extraction.json"
    write(latest, {**db.read_json(latest), "file_hash": "truncated",
                   "attempted_at": "2030-01-01T00:00:00Z"})
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["file_hash"] == "a" * 64
    assert bundle["metadata_status"] == "verified"
    assert bundle["channels"] == ["latest", "stable"]


@pytest.mark.parametrize("difference", ["hash_case", "digest_spelling"])
@pytest.mark.parametrize("latest_list", ["verified", "missing"])
def test_equivalent_binary_uses_best_available_patch_list(tmp_path, difference, latest_list):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        raw = folder / f"demo-{channel}-patches-bundle.json"
        proof = folder / f"demo-{channel}-extraction.json"
        patches = folder / f"demo-{channel}-patches-list.json"
        status = db.read_json(proof)
        if difference == "hash_case" and channel == "stable":
            status["file_hash"] = status["file_hash"].upper()
        if difference == "digest_spelling":
            checksum = ("sha256:" if channel == "latest" else "") + "a" * 64
            write(raw, {**db.read_json(raw), "provider_digest": checksum})
        day = "01" if channel == "latest" else "02"
        status["attempted_at"] = f"2026-02-{day}T00:00:00Z"
        if channel == "stable":
            payload = db.read_json(patches)
            payload["patches"][0]["name"] = "Updated inventory"
            write(patches, payload)
            status["patch_list_hash"] = db.digest(patches.read_bytes())
        if latest_list == "missing":
            status["status"] = "runtime_parsing_failure"
            if channel == "latest":
                patches.unlink()
        write(proof, status)

    directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert bundle["channels"] == ["latest", "stable"]
    assert bundle["patch_list_available"]
    assert bundle["metadata_status"] == ("verified" if latest_list == "verified" else "unverified")
    item = db.read_json(directory / "history.json")[bundle["id"]]
    assert [patch["name"] for patch in item["patches"]] == ["Updated inventory"]


def test_hash_letter_case_cannot_displace_verified_channel(tmp_path):
    folder = fixture(tmp_path)
    latest = folder / "demo-latest-extraction.json"
    proof = db.read_json(latest)
    write(latest, {**proof, "status": "runtime_parsing_failure", "file_hash": "A" * 64,
                   "attempted_at": "2030-01-01T00:00:00Z"})
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["metadata_status"] == "verified"
    assert bundle["patch_count"] == 1
    assert bundle["patch_refresh_attempted_at"] == "2030-01-01T00:00:00Z"


@pytest.mark.parametrize(("field", "invalid"), [
    ("version", {"v": 1}), ("download_url", ["bad"]), ("download_url", "https://[broken"),
    ("download_url", "bundle.rvp"), ("download_url", "file:///bundle.rvp"),
    ("download_url", "https:///bundle.rvp"), ("download_url", "https://example.test:bad/bundle.rvp"),
    ("bundle_type", {}), ("bundle_type", "Unknown"), ("provider_digest", {"value": "broken"}),
    ("provider_digest", "\ud800"), ("description", "\ud800"), ("integrations", {"size": 1e999}),
])
def test_malformed_channel_metadata_does_not_interrupt_healthy_release(tmp_path, field, invalid):
    folder = fixture(tmp_path)
    latest = folder / "demo-latest-patches-bundle.json"
    latest.write_text(json.dumps({**db.read_json(latest), field: invalid}), encoding="utf-8")
    write(tmp_path / "internal/cache/history/releases.json", {
        "https://github.com/owner/demo": {"v1": False}
    })
    directory, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["channels"] == ["stable"]
    assert bundle["metadata_status"] == "verified"
    missing = db.read_json(directory / "availability.json")["missing"]
    assert any(row["channel"] == "latest" and row["reason"] == "invalid_bundle" for row in missing)


@pytest.mark.parametrize(("field", "invalid"), [
    ("file_hash", "short"), ("patcher_runtime", ""), ("provider_digest", "sha256:" + "b" * 64),
    ("patch_metadata_version", "v0"), ("extraction_status", "runtime_parsing_failure"),
    ("patch_list_available", False),
    ("patch_metadata_schema_version", float(db.PATCH_METADATA_SCHEMA_VERSION)),
    ("patch_completeness_version", True),
    ("provider_digest", "changed-opaque-token"), ("provider_digest", {"value": "broken"}),
    ("provider_digest", ["broken"]),
])
def test_snapshot_only_bundle_requires_complete_verification(tmp_path, field, invalid):
    folder = fixture(tmp_path)
    directory, _ = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    path = directory / "history.json"
    history = db.read_json(path)
    for item in history.values():
        item["bundle"][field] = invalid
    write(path, history)
    for raw in folder.glob("*-patches-bundle.json"):
        raw.unlink()

    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["metadata_status"] == "unverified"
    assert bundle["need_patches_update"]
    assert bundle["patch_count"] == 0


@pytest.mark.parametrize("status", ["provider_cooldown", "artifact_download_timeout"])
@pytest.mark.parametrize("reconfirmed", [False, True])
def test_hashless_retry_preserves_retirement_time(tmp_path, status, reconfirmed):
    from scripts.refresh_app_metadata import fresh_packages

    folder = fixture(tmp_path)
    latest = folder / "demo-latest-extraction.json"
    stable = folder / "demo-stable-extraction.json"
    (folder / "demo-latest-patches-list.json").unlink()
    retired = {"a" * 64: "2026-09-01T00:00:00Z"}
    write(latest, {
        **db.read_json(latest), "status": status, "file_hash": None, "runtime": None,
        "patch_list_hash": None, "attempted_at": "2026-09-03T00:00:00Z",
        "retired_inventories": retired,
    })
    if reconfirmed:
        write(stable, {**db.read_json(stable), "attempted_at": "2026-09-02T00:00:00Z"})

    base, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundle["metadata_status"] == ("verified" if reconfirmed else "missing")
    assert bundle["patch_count"] == int(reconfirmed)
    assert bool(fresh_packages(tmp_path)) is reconfirmed
    item, = db.read_json(base / "history.json").values()
    assert item.get("retired_inventories") == (None if reconfirmed else retired)
    assert "retired_inventories" not in bundle
    if not reconfirmed:
        (tmp_path / "internal").rename(tmp_path / "previous-runner")
        db.restore_catalog_cache(tmp_path)
        restored = list((tmp_path / "internal/cache").glob("*/*/*-extraction.json"))
        assert restored
        for proof in restored:
            record = db.read_json(proof)
            assert record["retired_inventories"] == retired
            assert record["file_hash"] is None and not record.get("retained_audit_file_hash")


@pytest.mark.parametrize("channel", ["latest", "stable"])
def test_new_observation_reinstates_matching_sibling_proof_immediately(tmp_path, channel):
    from scripts.refresh_app_metadata import fresh_packages

    folder = fixture(tmp_path)
    other = "stable" if channel == "latest" else "latest"
    proof = folder / f"demo-{other}-extraction.json"
    record = folder / f"demo-{channel}-extraction.json"
    (folder / f"demo-{channel}-patches-list.json").unlink()
    write(proof, {**db.read_json(proof), "attempted_at": "2026-09-01T00:00:00Z"})
    failure = {
        **db.read_json(record), "status": "runtime_timeout", "runtime": None,
        "patch_list_hash": None, "terminal": False,
    }
    cutoff = "2026-09-02T00:00:00Z"
    write(record, {
        **failure, "file_hash": "b" * 64, "attempted_at": cutoff,
        "retired_inventories": {"a" * 64: cutoff},
    })
    assert db.build_database(tmp_path, restore=False)["counts"]["patches"] == 0

    # A failed inspection still identifies the bytes. The sibling supplies the actual proof.
    observed = "2026-09-03T00:00:00Z"
    write(record, {**failure, "file_hash": "A" * 64, "attempted_at": observed})
    apps = fresh_packages(tmp_path)
    base, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundle["metadata_status"] == "verified" and bundle["patch_count"] == 1
    assert bundle["patch_refresh_attempted_at"] == observed
    assert set(apps) == {"com.video"}
    item, = db.read_json(base / "history.json").values()
    assert "a" * 64 not in item.get("retired_inventories", {})


def test_obsolete_proof_preserves_independent_retirements(tmp_path):
    from scripts.refresh_app_metadata import fresh_packages

    folder = fixture(tmp_path)
    latest = folder / "demo-latest-extraction.json"
    stable = folder / "demo-stable-extraction.json"
    proof = {**db.read_json(latest), "attempted_at": "2026-09-01T00:00:00Z"}
    write(stable, proof)
    retired = {"a" * 64: "2026-09-03T00:00:00Z"}
    write(latest, {
        **proof, "file_hash": "b" * 64, "attempted_at": retired["a" * 64],
        "status": "runtime_timeout", "runtime": None, "patch_list_hash": None,
        "retired_inventories": retired,
    })
    (folder / "demo-latest-patches-list.json").unlink()
    db.build_database(tmp_path, restore=False)

    # Restoring an older cache must not resurrect C just because A was itself replaced by B.
    (folder / "demo-latest-patches-list.json").write_bytes(
        (folder / "demo-stable-patches-list.json").read_bytes()
    )
    earlier = {"c" * 64: "2026-09-02T00:00:00Z"}
    write(latest, {
        **proof, "attempted_at": earlier["c" * 64], "retired_inventories": earlier,
    })
    write(stable, {**proof, "file_hash": "c" * 64})
    apps = fresh_packages(tmp_path)
    base, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundle["metadata_status"] == "missing" and not bundle["patch_list_available"]
    assert not apps
    item, = db.read_json(base / "history.json").values()
    assert item["retired_inventories"] == {**earlier, **retired}


@pytest.mark.parametrize("hashless", [False, True])
def test_first_download_supersedes_older_sibling_across_timeout(tmp_path, hashless):
    from scripts.refresh_app_metadata import fresh_packages

    folder = fixture(tmp_path)
    latest = folder / "demo-latest-extraction.json"
    stable = folder / "demo-stable-extraction.json"
    proof = {**db.read_json(stable), "attempted_at": "2026-09-01T00:00:00Z"}
    if hashless:
        proof.update(
            status="artifact_download_timeout", file_hash=None, runtime=None, patch_list_hash=None,
            retained_audit_file_hash=proof["file_hash"],
            retained_audit_list_hash=proof["patch_list_hash"],
        )
    write(stable, proof)
    (folder / "demo-latest-patches-list.json").unlink()
    failure = {**db.read_json(latest), "runtime": None, "patch_list_hash": None, "terminal": False}
    observed = "2026-09-02T00:00:00Z"
    write(latest, {
        **failure, "status": "runtime_parsing_failure", "file_hash": "b" * 64,
        "attempted_at": observed,
    })
    apps = fresh_packages(tmp_path)
    _, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundle["file_hash"] == "b" * 64 and bundle["metadata_status"] == "missing"
    write(latest, {
        **failure, "status": "artifact_download_timeout", "file_hash": None,
        "attempted_at": "2026-09-03T00:00:00Z",
    })
    base, (retry,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert retry["metadata_status"] == "missing" and not retry["patch_list_available"]
    assert not apps and not fresh_packages(tmp_path)
    item, = db.read_json(base / "history.json").values()
    assert item["retired_inventories"] == {"a" * 64: observed}


@pytest.mark.parametrize("previously_verified", [False, True])
def test_snapshot_retirement_survives_a_partial_cache(tmp_path, previously_verified):
    from scripts.refresh_app_metadata import fresh_packages

    folder = fixture(tmp_path)
    latest = folder / "demo-latest-extraction.json"
    stable = folder / "demo-stable-extraction.json"
    if previously_verified:
        db.build_database(tmp_path, restore=False)
    retired = {"a" * 64: "2026-09-01T00:00:00Z"}
    (folder / "demo-latest-patches-list.json").unlink()
    retry = {
        **db.read_json(latest), "status": "provider_cooldown", "file_hash": None,
        "patch_list_hash": None, "runtime": None, "attempted_at": "2026-09-03T00:00:00Z",
    }
    write(latest, {**retry, "retired_inventories": retired})
    first, (missing,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert missing["metadata_status"] == "missing"
    item, = db.read_json(first / "history.json").values()
    assert item["retired_inventories"] == retired

    # The retained snapshot ID can equal either the retry's ID or the old proof's ID.
    write(latest, retry)
    if previously_verified:
        (folder / "demo-latest-patches-bundle.json").unlink()
    _, (still_missing,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert still_missing["id"] == missing["id"]
    assert still_missing["metadata_status"] == "missing"
    assert not fresh_packages(tmp_path)

    patch_list = folder / "demo-stable-patches-list.json"
    original = patch_list.read_bytes()
    write(patch_list, {
        **db.read_json(patch_list),
        "patches": [{"name": "Independent", "compatiblePackages": {"com.other": None}}],
    })
    assert set(fresh_packages(tmp_path)) == {"com.other"}
    _, (edited,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert edited["metadata_status"] == "unverified"
    patch_list.write_bytes(original)
    write(stable, {**db.read_json(stable), "attempted_at": "2026-09-02T00:00:00Z"})
    _, (observed,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert observed["metadata_status"] == "verified" and observed["patch_count"] == 1
    assert set(fresh_packages(tmp_path)) == {"com.video"}


@pytest.mark.parametrize("bad_fields", [
    {"extraction_status": "runtime_parsing_failure"}, {"patcher_runtime": ""},
])
def test_snapshot_selects_the_alias_with_valid_proof(tmp_path, bad_fields):
    folder = fixture(tmp_path)
    directory, _ = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    path = directory / "history.json"
    history = db.read_json(path)
    good, = history.values()
    alias = "0" * 24
    history[alias] = {**good, "bundle": {**good["bundle"], "id": alias, **bad_fields}}
    write(path, history)
    for raw in folder.glob("*-patches-bundle.json"):
        raw.unlink()

    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["metadata_status"] == "verified"
    assert bundle["patch_count"] == 1


def test_noninteger_schema_version_requires_reextraction(tmp_path):
    fixture(tmp_path, metadata_schema_version=float(db.PATCH_METADATA_SCHEMA_VERSION))
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert bundle["metadata_status"] == "unverified"
    assert bundle["need_patches_update"]


def test_invalid_sidecar_shapes_remain_unverified(tmp_path):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        write(folder / f"demo-{channel}-extraction.json", [])
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    assert bundles[0]["metadata_status"] == "unverified"


@pytest.mark.parametrize("run_patches", [
    {"version": "v0"}, {"version": "v1", "download_url": "https://example.test/old.rvp"}, None,
])
def test_latest_channel_ignores_run_metadata_for_a_different_artifact(tmp_path, run_patches):
    folder = fixture(tmp_path)
    write(tmp_path / "config/sources.json", {
        "demo-latest": {"patches": "https://github.com/owner/demo", "latest": True},
    })
    raw = folder / "demo-latest-patches-bundle.json"
    write(raw, {**db.read_json(raw), "is_prerelease": False})
    if run_patches is not None:
        run_patches = {**run_patches, "release_url": "https://example.test/obsolete"}
    write(tmp_path / "internal/cache/bundle-run-metadata.json", {
        "bundles": {"demo-latest": {"is_prerelease": True, "patches": run_patches}},
    })
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert bundle["is_prerelease"] is False
    assert bundle["release_url"] is None


def test_channel_update_survives_an_interrupted_discovery_run(tmp_path):
    folder = fixture(tmp_path)
    source = "https://github.com/owner/demo"
    write(tmp_path / "config/sources.json", {"demo-latest": {"patches": source, "latest": True}})
    path = folder / "demo-latest-patches-bundle.json"
    raw = db.read_json(path)
    release_url = source + "/releases/tag/v1"
    # Discovery writes each channel before replacing the run-wide metadata file.
    write(path, {**raw, "release_url": release_url, "is_prerelease": False})
    write(tmp_path / "internal/cache/bundle-run-metadata.json", {
        "bundles": {"demo-latest": {"is_prerelease": True, "patches": {
            "version": raw["version"], "download_url": raw["download_url"],
            "release_url": source + "/releases/tag/old",
        }}},
    })

    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert (bundle["release_url"], bundle["is_prerelease"]) == (release_url, False)
    assert bundle["metadata_status"] == "verified"


def test_channel_checkpoint_supplies_release_url_when_run_metadata_is_missing(tmp_path):
    folder = fixture(tmp_path)
    source = "https://github.com/owner/demo"
    cached_url = source + "/releases/tag/v1"
    for path in folder.glob("*-patches-bundle.json"):
        write(path, {**db.read_json(path), "release_url": cached_url})
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert rows[0]["release_url"] == cached_url

    newer_channel_url = source + "/releases/current-v1"
    for path in folder.glob("*-patches-bundle.json"):
        write(path, {**db.read_json(path), "release_url": newer_channel_url})
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert rows[0]["release_url"] == newer_channel_url

    updated_url = source + "/releases/release-v1"
    save_history(tmp_path, db.read_json(tmp_path / "config/sources.json"), {source: [{
        "tag_name": "v1", "html_url": updated_url,
        "assets": [{"url": rows[0]["download_url"]}],
    }]})
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert rows[0]["release_url"] == updated_url


def test_latest_only_prerelease_survives_rebuild_without_run_metadata(tmp_path):
    fixture(tmp_path, verified=False)
    inventory_path = tmp_path / "config/sources.json"
    inventory = db.read_json(inventory_path)
    del inventory["demo-stable"]
    write(inventory_path, inventory)
    run_path = tmp_path / "internal/cache/bundle-run-metadata.json"
    release_url = "https://github.com/owner/demo/releases/tag/v1"
    write(
        run_path,
        {
            "bundles": {
                "demo-latest": {
                    "is_prerelease": True,
                    "patches": {"release_url": release_url},
                }
            }
        },
    )
    first = db.build_database(tmp_path)
    _, bundles = snapshot(tmp_path, first)
    assert bundles[0]["is_prerelease"] is True

    run_path.unlink()
    second = db.build_database(tmp_path)
    _, bundles = snapshot(tmp_path, second)
    assert bundles[0]["is_prerelease"] is True
    assert bundles[0]["release_url"] == release_url
    assert first == second

    write(run_path, {"bundles": {"demo-latest": {"is_prerelease": False}}})
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    assert bundles[0]["is_prerelease"] is False


def test_fresh_checkout_restores_current_channels_and_proof_from_snapshot(tmp_path):
    import shutil

    fixture(tmp_path)
    first = db.build_database(tmp_path)
    shutil.rmtree(tmp_path / "internal/cache")
    second = db.build_database(tmp_path)
    assert second == first
    _, bundles = snapshot(tmp_path, second)
    assert bundles[0]["channels"] == ["latest", "stable"]
    assert bundles[0]["metadata_status"] == "verified"
    assert bundles[0]["patch_count"] == 1
    assert all(
        url.startswith("https://api.example.test/api/v3/bundle?")
        for url in bundles[0]["import_urls"].values()
    )


def test_fresh_checkout_preserves_legacy_integrations(tmp_path):
    import shutil

    folder = fixture(tmp_path)
    integration = {"version": "v5", "url": "https://example.test/integrations.apk"}
    for channel in ("latest", "stable"):
        write(
            folder / f"demo-{channel}-patches-bundle.json",
            {
                "patches": {"version": "v1", "url": "https://example.test/demo.jar"},
                "integrations": integration,
            },
        )
    first = db.build_database(tmp_path)
    shutil.rmtree(tmp_path / "internal/cache")
    assert db.build_database(tmp_path) == first
    restored = db.read_json(folder / "demo-latest-patches-bundle.json")
    assert restored["integrations"] == integration


@pytest.mark.parametrize("change", ["deleted", "prerelease", "replacement"])
def test_current_restore_respects_newer_release_selection(tmp_path, change):
    folder = fixture(tmp_path)
    db.build_database(tmp_path)
    source = "https://github.com/owner/demo"
    download = "https://example.test/" + ("new.rvp" if change == "replacement" else "demo.rvp")
    releases = [] if change == "deleted" else [{
        "tag_name": "v1", "prerelease": change == "prerelease",
        "assets": [{"name": download.rsplit("/", 1)[-1], "browser_download_url": download}],
    }]
    save_history(tmp_path, db.read_json(tmp_path / "config/sources.json"), {source: releases})
    latest = folder / "demo-latest-patches-bundle.json"
    latest.unlink(missing_ok=True)
    stable = folder / "demo-stable-patches-bundle.json"
    assert not stable.exists()
    db.restore_catalog_cache(tmp_path)
    assert not stable.exists()
    if change == "prerelease":
        assert db.read_json(latest)["is_prerelease"] is True
    else:
        assert not latest.exists()


@pytest.mark.parametrize("step", ["discovery", "restore", "legacy-registry", "equivalent"])
def test_current_channel_respects_republished_asset_digest(tmp_path, step):
    folder = fixture(tmp_path)
    raw = folder / "demo-stable-patches-bundle.json"
    original_digest = "sha256:" + "a" * 64
    for path in folder.glob("*-patches-bundle.json"):
        write(path, {**db.read_json(path), "provider_digest": original_digest})
    db.build_database(tmp_path)
    source = "https://github.com/owner/demo"
    asset = {
        "name": "demo.rvp", "browser_download_url": "https://example.test/demo.rvp",
        "digest": "A" * 64 if step == "equivalent" else "sha256:" + "b" * 64,
    }
    proof = folder / "demo-stable-extraction.json"
    patches = folder / "demo-stable-patches-list.json"
    retained = proof.read_bytes(), patches.read_bytes()
    registry = save_history(tmp_path, db.read_json(tmp_path / "config/sources.json"), {
        source: [{"tag_name": "v1", "assets": [asset]}],
    })
    if step == "discovery":
        assert not raw.exists()
        return
    if step == "equivalent":
        assert raw.exists()
        _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
        assert bundles[0]["metadata_status"] == "verified"
        assert bundles[0]["channels"] == ["latest", "stable"]
        assert all(not row["is_latest"] for row in registry.values())
    if step == "legacy-registry":
        from scripts.history_files import write_index

        row, = registry.values()
        registered = tmp_path / row["cache_path"]
        alias = registered.parent / "demo-release-stable-patches-bundle.json"
        registered.rename(alias)
        write_index(tmp_path / "internal/cache/history/sources.json", {
            "demo-release-stable": {**row, "cache_path": alias.relative_to(tmp_path).as_posix()}
        })
    raw.unlink(missing_ok=True)
    db.restore_catalog_cache(tmp_path)
    assert raw.exists() == (step == "equivalent")
    assert (proof.read_bytes(), patches.read_bytes()) == retained


@pytest.mark.parametrize("missing_channel", [False, True])
@pytest.mark.parametrize(("checksum", "matching"), [
    ("sha256:" + "a" * 64, True), ("sha256:" + "b" * 64, False), ("opaque-tag", False),
])
@pytest.mark.parametrize("previous", [None, "  "])
def test_new_provider_checksum_requires_known_binary(
    tmp_path, missing_channel, checksum, matching, previous,
):
    folder = fixture(tmp_path)
    for path in folder.glob("*-patches-bundle.json"):
        write(path, {**db.read_json(path), "provider_digest": previous})
    db.build_database(tmp_path)
    channel = folder / "demo-stable-patches-bundle.json"
    if missing_channel:
        channel.unlink()
    source = "https://github.com/owner/demo"
    asset = {
        "name": "demo.rvp", "browser_download_url": "https://example.test/demo.rvp",
        "digest": checksum,
    }
    save_history(tmp_path, db.read_json(tmp_path / "config/sources.json"), {
        source: [{"tag_name": "v1", "assets": [asset]}],
    })
    if missing_channel:
        db.restore_catalog_cache(tmp_path)
    assert channel.is_file() == matching
    if not matching:
        return
    assert db.read_json(channel)["provider_digest"] == checksum
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundles[0]["channels"] == ["latest", "stable"]
    assert bundles[0]["metadata_status"] == "verified"


@pytest.mark.parametrize("same_binary", [True, False])
def test_current_restore_checks_selected_binary_without_provider_digest(tmp_path, same_binary):
    folder = fixture(tmp_path)
    db.build_database(tmp_path)
    db.restore_catalog_cache(tmp_path)
    history = tmp_path / "internal/cache/history"
    proof = next(history.rglob("*-extraction.json"))
    record = db.read_json(proof)
    record["file_hash"] = record["file_hash"].upper() if same_binary else "b" * 64
    write(proof, record)
    current = folder / "demo-stable-patches-bundle.json"
    current.unlink()
    db.restore_catalog_cache(tmp_path)
    assert current.exists() == same_binary
    assert db.read_json(proof) == record


@pytest.mark.parametrize(("status", "family", "expect_current"), [
    ("runtime_parsing_failure", "ReVanced:v22", False),
    ("runtime_parsing_failure", "ReVanced:V4", False),
    ("verified", "Morphe:V1", True),
])
def test_channel_recovery_uses_hash_from_the_selected_artifact(
    tmp_path, status, family, expect_current
):
    folder = fixture(tmp_path)
    db.build_database(tmp_path)
    db.restore_catalog_cache(tmp_path)
    proof = next((tmp_path / "internal/cache/history").rglob("*-extraction.json"))
    record = {**db.read_json(proof), "status": status, "bundle_type": family, "file_hash": "b" * 64}
    write(proof, record)
    current = folder / "demo-stable-patches-bundle.json"
    current.unlink()
    db.restore_catalog_cache(tmp_path)
    assert current.exists() == expect_current
    assert db.read_json(proof) == record


@pytest.mark.parametrize("different_binary", [False, True])
def test_current_restore_preserves_newer_extraction(tmp_path, different_binary):
    folder = fixture(tmp_path)
    db.build_database(tmp_path)
    raw = folder / "demo-stable-patches-bundle.json"
    patches = folder / "demo-stable-patches-list.json"
    proof = folder / "demo-stable-extraction.json"
    current = db.read_json(patches)
    current["patches"][0]["name"] = "Newly extracted patch"
    write(patches, current)
    status = db.read_json(proof)
    status["patch_list_hash"] = db.digest(patches.read_bytes())
    status["file_hash"] = "b" * 64 if different_binary else status["file_hash"].upper()
    write(proof, status)
    retained = patches.read_bytes(), proof.read_bytes()
    raw.unlink()
    db.restore_catalog_cache(tmp_path)
    assert (patches.read_bytes(), proof.read_bytes()) == retained
    assert raw.exists() == (not different_binary)


@pytest.mark.parametrize("damaged", [b"{", b"null", b'{"status":"verified"}'])
@pytest.mark.parametrize("location", ["channel", "history"])
def test_incomplete_extraction_record_isolated_during_channel_restore(tmp_path, damaged, location):
    folder = fixture(tmp_path)
    db.build_database(tmp_path)
    db.restore_catalog_cache(tmp_path)
    current = folder / "demo-latest-patches-bundle.json"
    other = folder / "demo-stable-patches-bundle.json"
    current.unlink()
    other.unlink()
    if location == "channel":
        proof = folder / "demo-latest-extraction.json"
    else:
        proof = next((tmp_path / "internal/cache/history").rglob("*-extraction.json"))
    proof.write_bytes(damaged)
    db.restore_catalog_cache(tmp_path)
    assert proof.read_bytes() == damaged
    assert not current.exists()
    assert other.exists() == (location == "channel")


@pytest.mark.parametrize("local_change", [
    "none", "new_release", "new_digest", "invalid_family", "different_checksum", "unverified",
    "no_proof",
])
def test_channel_restores_missing_patch_list_with_surviving_proof(tmp_path, local_change):
    folder = fixture(tmp_path)
    db.build_database(tmp_path)
    raw = folder / "demo-stable-patches-bundle.json"
    proof = folder / "demo-stable-extraction.json"
    patches = folder / "demo-stable-patches-list.json"
    original = patches.read_bytes()
    patches.unlink()
    if local_change == "new_release":
        write(raw, {**db.read_json(raw), "version": "v2", "download_url": "https://test/v2.rvp"})
    elif local_change == "new_digest":
        write(raw, {**db.read_json(raw), "provider_digest": "new-token"})
    elif local_change == "invalid_family":
        write(raw, {**db.read_json(raw), "bundle_type": {}})
    elif local_change == "unverified":
        write(proof, {**db.read_json(proof), "status": "runtime_parsing_failure"})
    elif local_change == "different_checksum":
        write(proof, {**db.read_json(proof), "patch_list_hash": "f" * 64})
    elif local_change == "no_proof":
        proof.unlink()
    raw_bytes = raw.read_bytes()
    proof_bytes = proof.read_bytes() if proof.exists() else None

    db.restore_catalog_cache(tmp_path)

    assert raw.read_bytes() == raw_bytes
    assert (proof.read_bytes() if proof.exists() else None) == proof_bytes
    if local_change == "none":
        assert patches.read_bytes() == original
    else:
        assert not patches.exists()


@pytest.mark.parametrize("case", ["truncated", "wrong_checksum", "newer_list"])
def test_restore_existing_channel_list_respects_extraction_proof(tmp_path, case):
    folder = fixture(tmp_path)
    db.build_database(tmp_path)
    patches = folder / "demo-stable-patches-list.json"
    proof = folder / "demo-stable-extraction.json"
    original = patches.read_bytes()
    if case == "newer_list":
        payload = db.read_json(patches)
        payload["patches"][0]["name"] = "Newly extracted patch"
        write(patches, payload)
    else:
        patches.write_bytes(b"{")
    if case == "wrong_checksum":
        write(proof, {**db.read_json(proof), "patch_list_hash": "b" * 64})
    local = patches.read_bytes()
    status = proof.read_bytes()

    db.restore_catalog_cache(tmp_path)

    assert patches.read_bytes() == (original if case == "truncated" else local)
    assert proof.read_bytes() == status


@pytest.mark.parametrize("damage", [b"{", b"null", b"{}", b"[]", b"\xff"])
@pytest.mark.parametrize("proof_state", ["matching", "conflicting", "missing"])
def test_damaged_channel_input_requires_matching_proof(tmp_path, damage, proof_state):
    folder = fixture(tmp_path)
    db.build_database(tmp_path)
    raw = folder / "demo-stable-patches-bundle.json"
    expected = db.read_json(raw)
    proof = folder / "demo-stable-extraction.json"
    if proof_state == "conflicting":
        write(proof, {**db.read_json(proof), "file_hash": "b" * 64})
    elif proof_state == "missing":
        proof.unlink()
    patches = folder / "demo-stable-patches-list.json"
    kept = patches.read_bytes(), proof.read_bytes() if proof.exists() else None
    raw.write_bytes(damage)

    db.restore_catalog_cache(tmp_path)

    if proof_state == "matching":
        restored = db.read_json(raw)
        assert (restored["version"], restored["download_url"]) == (
            expected["version"], expected["download_url"],
        )
    else:
        assert raw.read_bytes() == damage
    assert (patches.read_bytes(), proof.read_bytes() if proof.exists() else None) == kept


def test_public_options_keep_private_extraction_bytes(tmp_path):
    from scripts.catalog_records import catalog_records

    folder = fixture(tmp_path)
    keyed = {
        "color": {"default": "blue", "values": {"Red": "red"}},
        "toggle": {"key": "enabled", "default": False},
        "count": {"key": "", "default": 0},
        "unset": {"key": None, "default": None},
        "malformed": "not an option record",
    }
    expected = [
        {"key": "color", "default": "blue", "values": {"Red": "red"}},
        {"key": "enabled", "default": False},
        {"key": "count", "default": 0},
        {"key": "unset", "default": None},
    ]
    listed = [{"name": "quality", "default": [1, 2], "values": {"Both": [1, 2]}}]
    patches = [{"name": "Keyed", "options": keyed}, {"name": "List", "options": listed}]
    original = json.dumps({
        "version": "v1", "patches": patches,
        "metadata_schema_version": db.PATCH_METADATA_SCHEMA_VERSION,
    }, indent=4).encode()
    paths = list(folder.glob("*-patches-list.json"))
    for path in paths:
        path.write_bytes(original)
        proof = path.with_name(path.name.replace("-patches-list", "-extraction"))
        write(proof, {**db.read_json(proof), "patch_list_hash": db.digest(original)})

    manifest = db.build_database(tmp_path)
    base, (bundle,) = snapshot(tmp_path, manifest)
    assert bundle["metadata_status"] == "verified"
    assert db.read_json(base / "history.json")[bundle["id"]]["patches"] == patches
    _, records = catalog_records(tmp_path)
    rows = db.read_json(base / "patches/00000.json")
    assert [row["options"] for row in rows] == [expected, listed]
    assert [records["patch", row["id"]]["options"] for row in rows] == [expected, listed]
    assert rows[0]["options"][1]["default"] is False
    assert type(rows[0]["options"][2]["default"]) is int
    for path in paths:
        path.unlink()
    db.restore_catalog_cache(tmp_path)
    assert all(path.read_bytes() == original for path in paths)
    assert db.build_database(tmp_path) == manifest


def test_snapshot_restores_kotlin_patch_field_order_from_disk(tmp_path):
    import shutil

    folder = fixture(tmp_path)
    patches = [
        {"name": "Helper", "hidden": True},
        {"name": "Public", "compatiblePackages": {"com.zeta": None, "com.alpha": ["1"]}},
    ]
    payload = {
        "version": "v1", "patches": patches,
        "metadata_schema_version": db.PATCH_METADATA_SCHEMA_VERSION,
    }
    original = json.dumps(payload, ensure_ascii=False, indent=4).encode()
    for path in folder.glob("*-patches-list.json"):
        path.write_bytes(original)
        proof = path.with_name(path.name.replace("-patches-list.json", "-extraction.json"))
        write(proof, {**db.read_json(proof), "patch_list_hash": db.digest(original)})

    first = db.build_database(tmp_path)
    for path in folder.glob("*-patches-list.json"):
        path.unlink()
    db.restore_catalog_cache(tmp_path)

    for channel in ("latest", "stable"):
        assert (folder / f"demo-{channel}-patches-list.json").read_bytes() == original

    shutil.rmtree(tmp_path / "internal/cache")
    assert db.build_database(tmp_path) == first


def test_current_restore_requires_bytes_matching_surviving_proof(tmp_path):
    folder = fixture(tmp_path)
    db.build_database(tmp_path)
    raw = folder / "demo-stable-patches-bundle.json"
    patches = folder / "demo-stable-patches-list.json"
    original = patches.read_bytes()
    patches.write_bytes(original.rstrip())
    raw.unlink()
    db.restore_catalog_cache(tmp_path)
    assert raw.is_file()
    assert patches.read_bytes() == original


def test_interrupted_current_restore_retries_from_snapshot(tmp_path, monkeypatch):
    from scripts import historical_cache

    folder = fixture(tmp_path)
    db.build_database(tmp_path)
    raw = folder / "demo-stable-patches-bundle.json"
    proof = folder / "demo-stable-extraction.json"
    patches = folder / "demo-stable-patches-list.json"
    for path in (raw, proof, patches):
        path.unlink()
    write_atomic = historical_cache.atomic_write

    def interrupt(path, data):
        write_atomic(path, data)
        if path == patches:
            raise InterruptedError

    with monkeypatch.context() as scoped:
        scoped.setattr(historical_cache, "atomic_write", interrupt)
        with pytest.raises(InterruptedError):
            db.restore_catalog_cache(tmp_path)
    assert not raw.exists()
    db.restore_catalog_cache(tmp_path)
    assert db.read_json(raw)["version"] == "v1"
    assert db.read_json(proof)["patch_list_hash"] == db.digest(patches.read_bytes())


def test_snapshot_restore_preserves_new_discovery_results(tmp_path):
    import shutil

    for status in ("no_matching_release", "upstream_unavailable"):
        root = tmp_path / status
        fixture(root)
        db.build_database(root)
        shutil.rmtree(root / "internal/cache")
        write(
            root / "internal/cache/bundles/discovery-status.json",
            {
                "demo-latest": status,
                "demo-stable": status,
            },
        )
        path, bundles = snapshot(root, db.build_database(root))
        if status == "no_matching_release":
            assert all(bundle["channels"] == [] for bundle in bundles)
            unavailable = db.read_json(path / "availability.json")["missing"]
            assert len([row for row in unavailable if row["reason"] == "no_release"]) == 2
        else:
            assert bundles[0]["channels"] == ["latest", "stable"]
            assert bundles[0]["release_status"] == status


@pytest.mark.parametrize(("previous_flag", "status_value", "expect_dev"), [
    (None, None, True), (False, None, True), (True, None, False),
    (None, "no_matching_release", False),
])
def test_new_release_after_missing_snapshot(tmp_path, previous_flag, status_value, expect_dev):
    fixture(tmp_path)
    source = "https://gitlab.com/team/empty"
    inventory = db.read_json(tmp_path / "config/sources.json")
    cache = tmp_path / "internal/cache/bundles"
    status = cache / "discovery-status.json"
    write(status, {"empty-dev": "no_matching_release"})
    url = source + "/release/preview.rvp"
    release = {
        "tag_name": "preview", "prerelease": True,
        "assets": [{"name": "preview.rvp", "browser_download_url": url}],
    }
    previous = [] if previous_flag is None else [{**release, "prerelease": previous_flag}]
    save_history(tmp_path, inventory, {source: previous})
    db.build_database(tmp_path)

    save_history(tmp_path, inventory, {source: [release]})
    write(cache / "empty-patch-bundles/empty-dev-patches-bundle.json", {
        "version": "preview", "download_url": url, "is_prerelease": True,
    })
    # A cache interruption can leave the new input without its discovery-status entry.
    write(status, {} if status_value is None else {"empty-dev": status_value})
    path, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    preview = next(bundle for bundle in bundles if bundle["download_url"] == url)
    assert ("dev" in preview["channels"]) == expect_dev
    missing = db.read_json(path / "availability.json")["missing"]
    assert any(row["source_id"] == preview["source_id"] for row in missing) != expect_dev


def test_fresh_checkout_preserves_known_missing_channels(tmp_path):
    import shutil

    fixture(tmp_path)
    write(
        tmp_path / "internal/cache/bundles/discovery-status.json",
        {
            "empty-dev": "no_matching_release",
        },
    )
    first = db.build_database(tmp_path)
    shutil.rmtree(tmp_path / "internal/cache")
    assert db.build_database(tmp_path) == first


def test_pruning_generations_preserves_all_known_release_versions(tmp_path, monkeypatch):
    from scripts import snapshot_retention

    monkeypatch.setattr(snapshot_retention, "MAX_SNAPSHOT_GENERATIONS", 2)
    folder = fixture(tmp_path)
    first = db.build_database(tmp_path)
    for version in ("v2", "v3", "v4"):
        for channel in ("latest", "stable"):
            path = folder / f"demo-{channel}-patches-bundle.json"
            raw = db.read_json(path)
            raw.update(version=version, download_url=f"https://example.test/{version}.rvp")
            write(path, raw)
        current = db.build_database(tmp_path)
    assert not (tmp_path / "database" / first["snapshot"]).exists()
    assert len(list((tmp_path / "database/snapshots").iterdir())) == 2
    _, bundles = snapshot(tmp_path, current)
    assert {bundle["version"] for bundle in bundles} == {"v1", "v2", "v3", "v4"}


def test_oversized_generation_keeps_published_manifest(tmp_path, monkeypatch):
    import pytest

    from scripts import snapshot_retention

    monkeypatch.delenv("CATALOG_BACKEND", raising=False)
    folder = fixture(tmp_path)
    first = db.build_database(tmp_path)
    raw_path = folder / "demo-latest-patches-bundle.json"
    raw = db.read_json(raw_path)
    raw.update(version="v2", download_url="https://example.test/v2.rvp")
    write(raw_path, raw)
    monkeypatch.setattr(snapshot_retention, "MAX_SNAPSHOT_BYTES", 1)
    with pytest.raises(ValueError, match="publication budget"):
        db.build_database(tmp_path)
    assert db.read_json(tmp_path / "database/manifest.json") == first


def test_d1_backend_builds_generations_larger_than_the_pages_budget(tmp_path, monkeypatch):
    from scripts import snapshot_retention

    monkeypatch.setenv("CATALOG_BACKEND", "d1")
    folder = fixture(tmp_path)
    first = db.build_database(tmp_path)
    raw_path = folder / "demo-latest-patches-bundle.json"
    raw = db.read_json(raw_path)
    raw.update(version="v2", download_url="https://example.test/v2.rvp")
    write(raw_path, raw)
    monkeypatch.setattr(snapshot_retention, "MAX_SNAPSHOT_BYTES", 1)
    current = db.build_database(tmp_path)
    assert current["generation"] != first["generation"]
    assert db.read_json(tmp_path / "database/manifest.json") == current
    assert (tmp_path / "database" / first["snapshot"]).is_dir()


def test_site_publishes_retained_catalog_files_without_private_build_data(tmp_path):
    fixture(tmp_path)
    (tmp_path / "web").mkdir()
    (tmp_path / "shared").mkdir()
    (tmp_path / "web/index.html").write_text("Catalog")
    manifest = db.build_database(tmp_path)
    write(tmp_path / "database/repository-metadata.json", {"private": True})
    db.build_site(tmp_path)
    public = tmp_path / "site-dist/database"
    assert db.read_json(public / "manifest.json") == manifest
    assert not (public / "ids.json").exists()
    assert not (public / "repository-metadata.json").exists()
    assert not (public / "snapshot-history.json").exists()
    current = public / manifest["snapshot"]
    assert not (current / "history.json").exists()
    assert all((current / name).is_file() for name in manifest["files"])


def test_bundle_index_retains_full_descriptions_for_api_comparisons(tmp_path):
    folder = fixture(tmp_path)
    description = "Release notes\n" + "a" * 1000 + "\ntail-marker"
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-patches-bundle.json"
        raw = db.read_json(path)
        write(path, {**raw, "description": description})
    path, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    assert bundles[0]["description"] == description
    assert db.read_json(path / bundles[0]["detail_file"])["description"] == description
    changelogs = db.read_json(path / "changelogs.json")
    assert "description" not in changelogs["columns"]
    entries = [dict(zip(changelogs["columns"], row, strict=True)) for row in changelogs["rows"]]
    assert [entry["id"] for entry in entries] == [bundles[0]["id"]]
    assert entries[0]["version"] == "v1"
    assert entries[0]["created_at"] == "2026-01-01T00:00:00"


def test_unnamed_patches_and_empty_verified_bundles_survive_publication_and_restore(tmp_path):
    from scripts.validate_database import validate

    folder = fixture(tmp_path)
    for entries in (
        [
            {
                "name": None,
                "description": "Unnamed patch",
                "compatiblePackages": {"com.video": ["3.0"]},
            },
            {"description": "No name property"},
            {"name": ""},
        ],
        [],
    ):
        for channel in ("latest", "stable"):
            patch_path = folder / f"demo-{channel}-patches-list.json"
            write(
                patch_path,
                {
                    "version": "v1",
                    "patches": entries,
                    "metadata_schema_version": db.PATCH_METADATA_SCHEMA_VERSION,
                },
            )
            status_path = folder / f"demo-{channel}-extraction.json"
            status = db.read_json(status_path)
            status["patch_list_hash"] = db.digest(patch_path.read_bytes())
            status["completeness_version"] = 2
            write(status_path, status)
        manifest = db.build_database(tmp_path)
        path, bundles = snapshot(tmp_path, manifest)
        validate(tmp_path)
        assert bundles[0]["metadata_status"] == "verified"
        assert not bundles[0]["need_patches_update"]
        assert bundles[0]["patch_list_available"]
        assert bundles[0]["patch_count"] == len(entries)
        assert manifest["counts"]["patches"] == len(entries)
        stats = db.read_json(path / "patch-statistics.json")
        assert stats["nonnull"]["name"] == (1 if entries else 0)
        for file in folder.iterdir():
            file.unlink()
        db.restore_catalog_cache(tmp_path)
        restored = db.read_json(folder / "demo-latest-patches-list.json")
        assert restored["patches"] == entries
        assert db.read_json(folder / "demo-latest-extraction.json")["status"] == "verified"
        assert (
            snapshot(tmp_path, db.build_database(tmp_path))[1][0]["metadata_status"] == "verified"
        )


def terminal_fixture(root):
    folder = fixture(root, verified=False)
    write(root / "config/patcher-runtimes.json", {"worker": {}, "runtimes": []})
    for channel in ("latest", "stable"):
        write(
            folder / f"demo-{channel}-extraction.json",
            {
                "status": "runtime_parsing_failure",
                "version": "v1",
                "download_url": "https://example.test/demo.rvp",
                "file_hash": "a" * 64,
                "terminal": True,
                "bundle_type": "ReVanced:v22",
                "failure_fingerprint": db.runtime_fingerprint(root),
                "runtime_config_hash": db.runtime_config_hash(root),
                "parser_revision": db.parser_revision(root),
                "attempted_at": "2026-10-10T00:00:00Z",
            },
        )
    return folder


@pytest.mark.parametrize("terminal", [True, False])
def test_equivalent_binary_keeps_latest_retry_decision(tmp_path, terminal):
    folder = terminal_fixture(tmp_path)
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(path)
        if channel == "stable":
            status.update(
                file_hash="A" * 64, attempted_at="2026-10-11T00:00:00Z", terminal=terminal
            )
            (folder / "demo-stable-patches-list.json").unlink()
        else:
            status["terminal"] = not terminal
        write(path, status)

    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["patch_list_available"]
    assert bundle["metadata_status"] == "unverified"
    assert bundle["patch_refresh_attempted_at"] == "2026-10-11T00:00:00Z"
    assert bundle["extraction_terminal"] is terminal
    assert bundle["need_patches_update"] is not terminal


@pytest.mark.parametrize("same", [True, False])
def test_paused_download_orders_artifacts_not_retry_decisions(tmp_path, same):
    from scripts.refresh_app_metadata import fresh_packages
    from scripts.refresh_issues import extraction_issues, read_issues

    folder = terminal_fixture(tmp_path)
    current = folder / "demo-latest-extraction.json"
    other = folder / "demo-stable-extraction.json"
    observed = "2026-10-12T00:00:00Z"
    retry = "2026-10-11T00:00:00Z"
    first = db.read_json(current)
    write(current, {**first, "artifact_observed_at": observed})
    (folder / "demo-latest-patches-list.json").unlink()
    sibling_hash = ("a" if same else "b") * 64
    sibling_list = folder / "demo-stable-patches-list.json"
    write(other, {
        **first, "attempted_at": retry, "file_hash": sibling_hash,
        "terminal": False, "status": "runtime_initialization_failure",
        "retained_audit_file_hash": sibling_hash,
        "retained_audit_list_hash": db.digest(sibling_list.read_bytes()),
    })
    extraction_issues(tmp_path, observed)
    assert not read_issues(tmp_path)
    directory, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundle["file_hash"] == first["file_hash"]
    assert bundle["need_patches_update"] is same
    assert bundle["patch_refresh_attempted_at"] == (retry if same else first["attempted_at"])
    assert bool(fresh_packages(tmp_path)) is same
    item, = db.read_json(directory / "history.json").values()
    assert item["artifact_observed_at"] == observed
    assert "artifact_observed_at" not in bundle
    (tmp_path / "internal").rename(tmp_path / "previous-runner")
    db.restore_catalog_cache(tmp_path)
    restored = db.read_json(current)
    assert restored["attempted_at"] == bundle["patch_refresh_attempted_at"]
    assert restored["artifact_observed_at"] == observed
    assert restored["terminal"] is not same


def test_terminal_rejection_survives_fresh_runner_restore_without_reporting_verified(tmp_path):
    from scripts.validate_database import validate

    folder = terminal_fixture(tmp_path)
    _path, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    bundle = bundles[0]
    assert bundle["extraction_terminal"]
    assert not bundle["need_patches_update"]
    assert bundle["metadata_status"] == "unverified"
    assert bundle["patch_count"] == 0
    validate(tmp_path)
    for file in folder.iterdir():
        file.unlink()
    db.restore_catalog_cache(tmp_path)
    for location in (folder, tmp_path / "internal/cache/history"):
        statuses = [db.read_json(p) for p in location.rglob("*-extraction.json")]
        assert statuses and all(s["terminal"] for s in statuses)
        assert all(s["runtime_config_hash"] == db.runtime_config_hash(tmp_path) for s in statuses)
    assert not snapshot(tmp_path, db.build_database(tmp_path))[1][0]["need_patches_update"]


def test_build_checks_parser_once_and_requeues_after_compatibility_change(tmp_path, monkeypatch):
    shim = tmp_path / "bundle-parser/src/main/java/compat/Reference.java"
    shim.parent.mkdir(parents=True)
    shim.write_text("original")
    terminal_fixture(tmp_path)
    parser_revision = db.parser_revision
    revisions = []

    def counted_revision(root):
        revision = parser_revision(root)
        revisions.append(revision)
        return revision

    monkeypatch.setattr(db, "parser_revision", counted_revision)
    before = db.build_database(tmp_path)
    assert snapshot(tmp_path, before)[1][0]["extraction_terminal"]
    assert len(revisions) == 1
    shim.write_text("modified")
    after = db.build_database(tmp_path)
    assert snapshot(tmp_path, after)[1][0]["need_patches_update"]
    assert len(revisions) == 2
    assert revisions[0] != revisions[1]


def test_changed_runtime_configuration_or_availability_requeues_terminal_rejections(tmp_path):
    folder = terminal_fixture(tmp_path)
    db.build_database(tmp_path)
    config = tmp_path / "config/patcher-runtimes.json"
    config.write_bytes(config.read_bytes() + b" ")
    bundle = snapshot(tmp_path, db.build_database(tmp_path))[1][0]
    assert bundle["need_patches_update"] and not bundle["extraction_terminal"]
    # A changed installation manifest is sufficient even when config is identical.
    terminal_fixture(tmp_path)
    write(
        tmp_path / "bundle-parser/build/runtime-classpaths.json",
        {"new-runtime": {"available": True}},
    )
    bundle = snapshot(tmp_path, db.build_database(tmp_path))[1][0]
    assert bundle["need_patches_update"] and not bundle["extraction_terminal"]
    # Transient failures never inherit the permanent-failure pause.
    for channel in ("latest", "stable"):
        status_path = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(status_path)
        status.update(terminal=False, status="runtime_initialization_failure")
        write(status_path, status)
    assert snapshot(tmp_path, db.build_database(tmp_path))[1][0]["need_patches_update"]


def test_replaced_artifact_requeues_terminal_rejection(tmp_path):
    folder = terminal_fixture(tmp_path)
    db.build_database(tmp_path)
    for channel in ("latest", "stable"):
        raw_path = folder / f"demo-{channel}-patches-bundle.json"
        raw = db.read_json(raw_path)
        raw["provider_digest"] = "sha256:" + "b" * 64
        write(raw_path, raw)
    bundle = snapshot(tmp_path, db.build_database(tmp_path, restore=False))[1][0]
    assert bundle["need_patches_update"] and not bundle["extraction_terminal"]


def test_restore_does_not_turn_a_missing_inventory_into_an_empty_patch_list(tmp_path):
    import shutil

    folder = fixture(tmp_path, verified=False)
    for path in folder.glob("*-patches-list.json"):
        write(path, {"version": "v1", "patches": [None]})
    directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert bundle["metadata_status"] == "missing" and not bundle["patch_list_available"]

    assert bundle["patch_metadata_version"] is None
    # Older snapshots can carry the version from an unreadable patch inventory.
    history = db.read_json(directory / "history.json")
    history[bundle["id"]]["bundle"]["patch_metadata_version"] = "v1"
    write(directory / "history.json", history)
    cache = tmp_path / "internal/cache"
    shutil.rmtree(cache)
    db.restore_catalog_cache(tmp_path)
    assert (folder / "demo-stable-patches-bundle.json").is_file()
    assert not list(cache.rglob("*-patches-list.json"))
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert rows[0]["metadata_status"] == "missing" and not rows[0]["patch_list_available"]


@pytest.mark.parametrize("description", [{"text": "Old format"}, False])
def test_invalid_patch_description_cannot_publish_a_verified_inventory(tmp_path, description):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-patches-list.json"
        data = db.read_json(path)
        data["patches"][0]["description"] = description
        write(path, data)
        proof_path = folder / f"demo-{channel}-extraction.json"
        proof = db.read_json(proof_path)
        write(proof_path, {**proof, "patch_list_hash": db.digest(path.read_bytes())})

    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert bundle["metadata_status"] == "missing"
    assert not bundle["patch_list_available"] and bundle["need_patches_update"]


@pytest.mark.parametrize("restore", [False, True])
@pytest.mark.parametrize("damage", [
    "description", "position_with_helper", "position_without_helper",
])
def test_invalid_patch_inventory_in_previous_snapshot_is_retryable(tmp_path, restore, damage):
    import shutil

    folder = fixture(tmp_path)
    directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    history = db.read_json(directory / "history.json")
    item = history[rows[0]["id"]]
    if damage == "description":
        # Older builders accepted false as an empty description in their search index.
        item["patches"][0]["description"] = False
    else:
        item["patch_positions"] = [17]
        if damage == "position_with_helper":
            item["internal_patches"] = [{"name": "Helper", "hidden": True}]
    write(directory / "history.json", history)
    shutil.rmtree(tmp_path / "internal/cache")

    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=restore))
    bundle, = rows
    assert bundle["metadata_status"] == "missing"
    assert not bundle["patch_list_available"] and bundle["need_patches_update"]
    if restore:
        assert (folder / "demo-stable-patches-bundle.json").is_file()
        assert not list((tmp_path / "internal/cache").rglob("*-patches-list.json"))


@pytest.mark.parametrize("invalid_json", [r'"\ud800"', "1e400"], ids=["surrogate", "overflow"])
@pytest.mark.parametrize("origin", ["cache", "snapshot", "restored_snapshot"])
def test_unpublishable_patch_option_is_retryable(tmp_path, invalid_json, origin):
    import shutil

    folder = fixture(tmp_path)

    def damage(path, document, patch):
        patch["options"] = [{"value": "INVALID_OPTION_VALUE"}]
        payload = json.dumps(document).replace('"INVALID_OPTION_VALUE"', invalid_json)
        path.write_bytes(payload.encode("utf-8"))

    if origin == "cache":
        for path in folder.glob("*-patches-list.json"):
            document = db.read_json(path)
            damage(path, document, document["patches"][0])
            proof = path.with_name(path.name.replace("-patches-list.json", "-extraction.json"))
            write(proof, {**db.read_json(proof), "patch_list_hash": db.digest(path.read_bytes())})
    else:
        directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
        path = directory / "history.json"
        document = db.read_json(path)
        damage(path, document, document[rows[0]["id"]]["patches"][0])
        shutil.rmtree(tmp_path / "internal/cache")

    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=origin == "restored_snapshot"))
    bundle, = rows
    assert bundle["metadata_status"] == "missing"
    assert bundle["need_patches_update"] and not bundle["patch_list_available"]
    if origin == "restored_snapshot":
        assert not list((tmp_path / "internal/cache").rglob("*-patches-list.json"))


@pytest.mark.parametrize("invalid", [r'"\ud800"', "1e400"], ids=["surrogate", "overflow"])
@pytest.mark.parametrize("origin", ["cache", "snapshot", "restored_snapshot"])
def test_unpublishable_extraction_record_keeps_patch_list_retryable(tmp_path, invalid, origin):
    import shutil

    folder = fixture(tmp_path)

    def damage(path, document, record):
        record["runtime_attempts"] = [{"runtime": "test", "status": "failed", "cause": "BAD"}]
        path.write_bytes(json.dumps(document).replace('"BAD"', invalid).encode())

    if origin == "cache":
        for path in folder.glob("*-extraction.json"):
            record = db.read_json(path)
            damage(path, record, record)
    else:
        directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
        path = directory / "history.json"
        history = db.read_json(path)
        damage(path, history, history[rows[0]["id"]]["bundle"])
        shutil.rmtree(tmp_path / "internal/cache")

    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=origin == "restored_snapshot"))
    bundle, = rows
    assert bundle["metadata_status"] == "unverified"
    assert bundle["patch_list_available"] and bundle["need_patches_update"]
    assert bundle["runtime_attempts"] == []


@pytest.mark.parametrize(("field", "invalid"), [
    ("description", "\ud800"), ("integrations", {"size": float("inf")}),
    ("provider_digest", "\ud800"),
])
def test_snapshot_restore_handles_unpublishable_release_metadata(tmp_path, field, invalid):
    import shutil

    fixture(tmp_path)
    directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    path = directory / "history.json"
    history = db.read_json(path)
    history[rows[0]["id"]]["bundle"][field] = invalid
    path.write_text(json.dumps(history), encoding="utf-8")
    shutil.rmtree(tmp_path / "internal/cache")

    _, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    if field == "provider_digest":
        assert bundles == []
    else:
        bundle, = bundles
        assert bundle["metadata_status"] == "verified"
        assert bundle[field] == ("" if field == "description" else None)


@pytest.mark.parametrize("restore", [False, True])
def test_invalid_snapshot_artifacts_preserve_healthy_sibling(tmp_path, restore):
    import shutil

    fixture(tmp_path)
    directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    history_path = directory / "history.json"
    history = db.read_json(history_path)
    identifier = rows[0]["id"]
    item = history[identifier]
    invalid_fields = [
        ("version", ["v2"]), ("download_url", {"url": "https://test/v2.rvp"}),
        ("download_url", "https://[broken"), ("source_id", {}),
        ("bundle_type", ["Reseam"]),
    ]
    for number, (field, value) in enumerate(invalid_fields, start=2):
        key = f"{number:024x}"
        damaged = {**item["bundle"], "id": key, "version": f"v{number}", field: value}
        history[key] = {**item, "bundle": damaged}
    history["f" * 24] = {"bundle": None}
    write(history_path, history)
    shutil.rmtree(tmp_path / "internal/cache")

    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=restore))
    assert [(row["id"], row["version"], row["metadata_status"]) for row in bundles] == [
        (identifier, "v1", "verified")
    ]


@pytest.mark.parametrize(("saved_channels", "expected"), [
    (None, []), ("unstable", []), (["stable", {"invalid": True}], ["stable"]),
])
def test_channel_restore_uses_only_known_channel_names(tmp_path, saved_channels, expected):
    import shutil

    fixture(tmp_path)
    directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    history_path = directory / "history.json"
    history = db.read_json(history_path)
    identifier = rows[0]["id"]
    history[identifier]["bundle"]["channels"] = saved_channels
    write(history_path, history)
    shutil.rmtree(tmp_path / "internal/cache")

    _, rows = snapshot(tmp_path, db.build_database(tmp_path))
    bundle, = rows
    assert (bundle["id"], bundle["channels"], bundle["metadata_status"]) == (
        identifier, expected, "verified",
    )


def test_publishable_sibling_keeps_unicode_and_numeric_patch_options(tmp_path):
    folder = fixture(tmp_path)
    options = [{"label": "Rocket \U0001f680", "value": 1e200}]
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-patches-list.json"
        document = db.read_json(path)
        values = [{"value": "\ud800"}] if channel == "latest" else options
        document["patches"][0]["options"] = values
        path.write_bytes(json.dumps(document).encode())
        proof = folder / f"demo-{channel}-extraction.json"
        write(proof, {**db.read_json(proof), "patch_list_hash": db.digest(path.read_bytes())})

    directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert bundle["metadata_status"] == "verified"
    item = db.read_json(directory / "history.json")[bundle["id"]]
    assert item["patches"][0]["options"] == options


@pytest.mark.parametrize("has_valid_sibling", [False, True])
def test_invalid_publisher_fields_do_not_displace_valid_metadata(tmp_path, has_valid_sibling):
    folder = fixture(tmp_path)
    signature = "https://example.test/patches.asc"
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-patches-bundle.json"
        valid = has_valid_sibling and channel == "stable"
        write(path, {
            **db.read_json(path),
            "description": "Release notes" if valid else {"text": "Malformed"},
            "signature_download_url": signature if valid else ["Malformed"],
        })
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert bundle["description"] == ("Release notes" if has_valid_sibling else "")
    assert bundle["signature_download_url"] == (signature if has_valid_sibling else None)
    assert bundle["metadata_status"] == "verified"


def test_damaged_channel_inventory_keeps_healthy_alias_publishable(tmp_path):
    folder = fixture(tmp_path)
    (folder / "demo-latest-patches-list.json").write_bytes(b"[" * 12_000)
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = rows
    assert bundle["metadata_status"] == "verified" and bundle["patch_count"] == 1


@pytest.mark.parametrize(("version", "patches"), [(None, []), ("", []), ("", [{"name": "Demo"}])])
def test_invalid_inventory_version_is_missing_metadata(tmp_path, version, patches):
    folder = fixture(tmp_path, verified=False)
    inventory = {"version": version, "patches": patches}
    for channel in ("latest", "stable"):
        write(folder / f"demo-{channel}-patches-list.json", inventory)
    bundle = snapshot(tmp_path, db.build_database(tmp_path))[1][0]
    assert bundle["metadata_status"] == "missing"
    assert not bundle["patch_list_available"] and bundle["need_patches_update"]


def test_newer_rejection_replaces_older_extracted_provider_digest(tmp_path):
    from scripts.validate_database import validate

    folder = terminal_fixture(tmp_path)
    raw = db.read_json(folder / "demo-latest-patches-bundle.json")
    raw["provider_digest"] = "new-provider-digest"
    for channel in ("latest", "stable"):
        write(folder / f"demo-{channel}-patches-bundle.json", raw)
        status_path = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(status_path)
        status.update(provider_digest="new-provider-digest", runtime="test:new-runtime")
        write(status_path, status)
    # Visit an obsolete extraction before the fresh channel extraction, while
    # discovery has already updated both inputs to the same provider digest.
    history = tmp_path / "internal/cache/history/aaa-patch-bundles"
    key = "aaa-stable"
    raw_path = history / f"{key}-patches-bundle.json"
    write(raw_path, raw)
    write(
        history / f"{key}-extraction.json",
        {
            **status,
            "provider_digest": "old-provider-digest",
            "runtime": "test:old-runtime",
            "attempted_at": "2026-10-01T00:00:00Z",
        },
    )
    write(
        tmp_path / "internal/cache/history/sources.json",
        {
            key: {
                "patches": "https://github.com/owner/demo",
                "alias": "demo",
                "historical": True,
                "cache_path": raw_path.relative_to(tmp_path).as_posix(),
            },
        },
    )
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle = bundles[0]
    assert bundle["extraction_terminal"] and not bundle["need_patches_update"]
    assert bundle["extracted_provider_digest"] == "new-provider-digest"
    assert bundle["patcher_runtime"] == "test:new-runtime"
    validate(tmp_path)
    # Fresh-runner restoration must retain the newer context as well.
    for file in folder.iterdir():
        file.unlink()
    db.restore_catalog_cache(tmp_path)
    restored = db.read_json(folder / "demo-latest-extraction.json")
    assert restored["terminal"] and restored["provider_digest"] == "new-provider-digest"


def test_valid_fallback_metadata_wins_over_missing_or_stale_history(tmp_path):
    for history_state in ("missing", "stale"):
        for label, entries in (
            ("named", [{"name": "New fallback", "description": "Current metadata"}]),
            ("unnamed", [{"name": None, "description": "Current unnamed metadata"}]),
            ("empty", []),
        ):
            root = tmp_path / history_state / label
            folder = fixture(root, verified=False)
            for channel in ("latest", "stable"):
                write(
                    folder / f"demo-{channel}-patches-list.json",
                    {
                        "version": "v1",
                        "patches": entries,
                    },
                )
            history = root / "internal/cache/history/aaa-patch-bundles"
            key = "aaa-stable"
            raw_path = history / f"{key}-patches-bundle.json"
            write(raw_path, db.read_json(folder / "demo-latest-patches-bundle.json"))
            if history_state == "stale":
                write(
                    history / f"{key}-patches-list.json",
                    {
                        "version": "v0",
                        "patches": [{"name": "Obsolete fallback"}],
                    },
                )
            write(
                root / "internal/cache/history/sources.json",
                {
                    key: {
                        "patches": "https://github.com/owner/demo",
                        "alias": "demo",
                        "historical": True,
                        "cache_path": raw_path.relative_to(root).as_posix(),
                    },
                },
            )
            manifest = db.build_database(root, restore=False)
            path, bundles = snapshot(root, manifest)
            bundle = bundles[0]
            assert bundle["metadata_status"] == "unverified"
            assert bundle["patch_list_available"] and bundle["need_patches_update"]
            assert bundle["patch_metadata_version"] == "v1"
            assert manifest["counts"]["patches"] == len(entries)
            index = db.read_json(path / "patch-index.json")
            rows = [row for page in index["pages"] for row in db.read_json(path / page)]
            assert [row["description"] for row in rows] == [
                entry["description"] for entry in entries
            ]
            for file in folder.iterdir():
                file.unlink()
            db.restore_catalog_cache(root)
            restored = db.read_json(folder / "demo-latest-patches-list.json")
            assert restored["version"] == "v1" and restored["patches"] == entries


def test_empty_compatible_versions_do_not_create_unrestricted_packages(tmp_path):
    from jsonschema import Draft202012Validator

    from scripts.catalog_records import catalog_records

    folder = fixture(tmp_path)
    entries = [
        {"name": "Universal", "compatiblePackages": None},
        {"name": "Any version", "compatiblePackages": {"com.any": None}},
        {"name": "No versions", "compatiblePackages": {"com.none": []}},
        {
            "name": "Restricted",
            "compatiblePackages": [{"name": "com.specific", "versions": ["1.0"]}],
        },
        {
            "name": None,
            "description": None,
            "compatiblePackages": [
                {"name": "com.array.any", "versions": None},
                {"name": "com.array.none", "versions": []},
            ],
        },
    ]
    payload = {
        "version": "v1",
        "metadata_schema_version": db.PATCH_METADATA_SCHEMA_VERSION,
        "patches": entries,
    }
    schema = db.read_json(db.ROOT / "schemas/patch_list.schema.json")
    Draft202012Validator(schema).validate(payload)
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-patches-list.json"
        write(path, payload)
        marker = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(marker)
        status["patch_list_hash"] = db.digest(path.read_bytes())
        write(marker, status)
    manifest = db.build_database(tmp_path, restore=False)
    path, bundles = snapshot(tmp_path, manifest)
    records = db.read_json(path / "package-records.json")
    assert {(p["name"], p["version"]) for p in records} == {
        ("com.any", None),
        ("com.array.any", None),
        ("com.specific", "1.0"),
    }
    index = db.read_json(path / "patch-index.json")
    assert set(index["packages"]) == {"com.any", "com.array.any", "com.specific"}
    rows = [p for page in index["pages"] for p in db.read_json(path / page)]
    assert next(p for p in rows if p["name"] == "No versions")["packages"] == []
    _, d1_records = catalog_records(tmp_path)
    patches = {row["name"]: row for (kind, _), row in d1_records.items() if kind == "patch"}
    assert patches["No versions"]["compatiblePackages"] == []
    assert patches["Universal"]["compatiblePackages"] == []
    assert patches["No versions"]["universal"] is False
    assert "universal" not in patches["Universal"]
    assert manifest["counts"]["patches"] == len(entries)
    assert bundles[0]["patch_count"] == len(entries)
    for file in folder.iterdir():
        file.unlink()
    db.restore_catalog_cache(tmp_path)
    assert db.read_json(folder / "demo-latest-patches-list.json") == payload


def test_old_morphe_and_legacy_compatibility_proof_requires_reextraction(tmp_path):
    for family in ("Morphe:V1", "ReVanced:v21", "ReVanced:v22"):
        root = tmp_path / family.replace(":", "-")
        folder = fixture(root, metadata_schema_version=2)
        for channel in ("latest", "stable"):
            path = folder / f"demo-{channel}-patches-bundle.json"
            raw = db.read_json(path)
            raw["bundle_type"] = family
            write(path, raw)
        manifest = db.build_database(root, restore=False)
        path, bundles = snapshot(root, manifest)
        assert bundles[0]["metadata_status"] == "unverified"
        assert bundles[0]["need_patches_update"]
        assert bundles[0]["patch_list_available"]
        # Restoration must not silently label old normalized metadata as current.
        for file in folder.iterdir():
            file.unlink()
        db.restore_catalog_cache(root)
        assert (
            db.read_json(folder / "demo-latest-patches-list.json")["metadata_schema_version"] == 2
        )
        assert snapshot(root, db.build_database(root))[1][0]["need_patches_update"]
        for channel in ("latest", "stable"):
            patch_path = folder / f"demo-{channel}-patches-list.json"
            payload = db.read_json(patch_path)
            payload["metadata_schema_version"] = db.PATCH_METADATA_SCHEMA_VERSION
            write(patch_path, payload)
            marker = folder / f"demo-{channel}-extraction.json"
            status = db.read_json(marker)
            status["patch_list_hash"] = db.digest(patch_path.read_bytes())
            write(marker, status)
        _, bundles = snapshot(root, db.build_database(root, restore=False))
        assert bundles[0]["metadata_status"] == "verified"
        assert not bundles[0]["need_patches_update"]
        for file in folder.iterdir():
            file.unlink()
        db.restore_catalog_cache(root)
        assert (
            db.read_json(folder / "demo-latest-patches-list.json")["metadata_schema_version"]
            == db.PATCH_METADATA_SCHEMA_VERSION
        )


def test_repeated_package_compatibility_retains_all_public_relationships(tmp_path):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-patches-list.json"
        payload = db.read_json(path)
        payload["patches"][0]["compatiblePackages"] = [
            {"name": "com.app", "versions": ["1.0", "2.0"]},
            {"name": "com.app", "versions": None},
        ]
        write(path, payload)
        marker = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(marker)
        status["patch_list_hash"] = db.digest(path.read_bytes())
        write(marker, status)
    path, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundles[0]["metadata_status"] == "verified"
    assert {(p["name"], p["version"]) for p in db.read_json(path / "package-records.json")} == {
        ("com.app", None),
        ("com.app", "1.0"),
        ("com.app", "2.0"),
    }
    index = db.read_json(path / "patch-index.json")
    rows = [p for page in index["pages"] for p in db.read_json(path / page)]
    assert rows[0]["packages"] == [
        {"name": "com.app", "versions": ["1.0", "2.0"], "app_name": "com.app", "icon_url": None},
        {"name": "com.app", "versions": [], "app_name": "com.app", "icon_url": None},
    ]


def test_bundle_icon_metadata_is_published_for_site_and_api(tmp_path):
    fixture(tmp_path)
    write(
        tmp_path / "database/repository-metadata.json",
        {
            "https://github.com/owner/demo": {
                "source_metadatum": {
                    "owner_avatar_url": "https://avatars.test/owner.png",
                    "bundle_icon_url": "https://raw.test/patches-bundle.png",
                }
            }
        },
    )
    manifest = db.build_database(tmp_path)
    folder, _ = snapshot(tmp_path, manifest)
    source = next(row for row in db.read_json(folder / "sources.json") if row["repo"] == "demo")
    assert source["source_metadatum"]["bundle_icon_url"] == "https://raw.test/patches-bundle.png"
    assert source["source_metadatum"]["owner_avatar_url"] == "https://avatars.test/owner.png"


def test_catalog_filters_unsafe_cached_repository_images(tmp_path):
    fixture(tmp_path)
    write(tmp_path / "database/repository-metadata.json", {
        "https://github.com/owner/demo": {
            "source_metadatum": {
                "owner_avatar_url": "https://user@avatars.test/owner.png",
                "bundle_icon_url": "https://raw.test:bad/patches-bundle.png",
                "repo_stars": 37,
            }
        }
    })
    folder, _ = snapshot(tmp_path, db.build_database(tmp_path))
    source = next(row for row in db.read_json(folder / "sources.json") if row["repo"] == "demo")
    metadata = source["source_metadatum"]
    assert metadata["owner_avatar_url"] is None
    assert metadata["bundle_icon_url"] is None
    assert metadata["repo_stars"] == 37


def test_site_versions_complete_asset_graph_and_invalidates_cached_modules(tmp_path):
    import re
    import shutil

    fixture(tmp_path)
    for directory in ("web", "shared"):
        shutil.copytree(db.ROOT / directory, tmp_path / directory)
    manifest = db.build_database(tmp_path)
    db.build_site(tmp_path)
    site = tmp_path / "site-dist"
    html = (site / "index.html").read_text(encoding="utf-8")
    entry_urls = re.findall(r'(?:src|href)="([^"]+\.(?:js|css))"', html)
    local_urls = [url for url in entry_urls if not url.startswith("https:")]
    assert len(local_urls) == 4  # Theme, browsing startup, stylesheet and application entry.
    assert all(re.fullmatch(r"[\w-]+\.[a-f0-9]{16}\.(?:js|css)", url) for url in local_urls)
    assert all((site / url).is_file() for url in local_urls)
    # Every transitive local import and configuration fetch must exist.
    for document in list(site.rglob("*.js")) + list(site.rglob("*.html")):
        for relative in re.findall(
            r"""["']((?:\./|\.\./)[^"']+\.(?:js|json))["']""",
            document.read_text(encoding="utf-8"),
        ):
            assert (document.parent / relative).is_file(), (document, relative)
            assert re.search(r"\.[a-f0-9]{16}\.", relative), relative
    assert db.read_json(site / "database/manifest.json") == manifest
    for url in local_urls:
        stable_url = re.sub(r"\.[a-f0-9]{16}(?=\.)", "", url)
        assert (site / stable_url).read_bytes() == (site / url).read_bytes()
    # Unchanged publications reuse URLs.
    db.build_site(tmp_path)
    assert (site / "index.html").read_text(encoding="utf-8") == html
    # A change only in a transitive module must invalidate the entry script too.
    module = tmp_path / "shared/catalog.js"
    module.write_text(
        module.read_text(encoding="utf-8") + "\n// Updated bundle labels.\n", encoding="utf-8"
    )
    db.build_site(tmp_path)
    updated = (site / "index.html").read_text(encoding="utf-8")
    assert updated != html
    assert all(url not in updated for url in local_urls)
    # Publication never edits development source references.
    assert 'src="app.js"' in (tmp_path / "web/index.html").read_text(encoding="utf-8")


def test_cached_unversioned_pages_can_still_load_after_publication(tmp_path):
    import shutil

    fixture(tmp_path)
    for directory in ("web", "shared"):
        shutil.copytree(db.ROOT / directory, tmp_path / directory)
    db.build_database(tmp_path)
    db.build_site(tmp_path)
    site = tmp_path / "site-dist"
    # Previously published HTML and modules can remain cached independently.
    # Their old asset URLs must still resolve during the migration.
    for relative in (
        "theme.js",
        "browse-startup.js",
        "style.css",
        "app.js",
        "config.json",
        "shared/catalog.js",
        "shared/hosts.js",
        "config/git-hosts.json",
    ):
        assert (site / relative).is_file(), relative


def test_header_svg_dimensions_do_not_depend_on_cached_css():
    from html.parser import HTMLParser

    class Icons(HTMLParser):
        def __init__(self):
            super().__init__()
            self.icons = []

        def handle_starttag(self, tag, attrs):
            if tag == "svg":
                self.icons.append(dict(attrs))

    markup = Icons()
    markup.feed((db.ROOT / "web/index.html").read_text(encoding="utf-8"))
    # Two theme icons, one GitHub icon, and the three browse filter chevrons.
    assert sorted(icon["width"] for icon in markup.icons) == ["18"] * 3 + ["20"] * 3
    assert all(
        icon["width"] == icon["height"] and icon["width"] in {"18", "20"}
        for icon in markup.icons
    )


def test_parser_adapter_fix_requeues_paused_failures_without_changing_runtime_configuration(
    tmp_path,
):
    terminal_fixture(tmp_path)
    config_hash = db.runtime_config_hash(tmp_path)
    assert not snapshot(tmp_path, db.build_database(tmp_path))[1][0]["need_patches_update"]
    adapter = tmp_path / "bundle-parser/src/main/kotlin/me/jman/parser/Adapter.kt"
    adapter.parent.mkdir(parents=True)
    adapter.write_text("// corrected adapter\n", encoding="utf8")
    bundle = snapshot(tmp_path, db.build_database(tmp_path))[1][0]
    assert db.runtime_config_hash(tmp_path) == config_hash
    assert bundle["need_patches_update"] and not bundle["extraction_terminal"]
