import asyncio
import hashlib
import json
import shutil
from pathlib import Path

import httpx
import pytest
from test_generate_database import fixture, snapshot

from scripts import discover_releases as discovery
from scripts import generate_database as db
from scripts.postgres_collation import text_key
from scripts.release_assets import artifact_signature, asset_extension, choose_patch_bundle
from scripts.release_history import save_history
from scripts.validate_json import BUNDLE_VALIDATOR


@pytest.fixture(autouse=True)
def isolate_release_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(discovery, "RELEASE_CACHE_FILE", tmp_path / "release_cache.json")


@pytest.mark.parametrize(
    ("url", "name", "expected"),
    [
        ("https://example.test/download/123", "patches.MPP", ".mpp"),
        ("https://example.test/patches.rvp?token=1", "arbitrary title", ".rvp"),
        ("https://example.test/checksum.txt", "patches.rvp", ".txt"),
        ("https://example.test/patches%2Empp", "patches.jar", ".mpp"),
        ("https://example.test/checksum%2Etxt", "patches.rvp", ".txt"),
        ("https://example.test/patches.rvp.asc", "patches.rvp", ".asc"),
    ],
)
def test_asset_name_fallback_keeps_concrete_url_authoritative(url, name, expected):
    assert asset_extension({"url": url, "name": name}) == expected


def test_source_jar_with_storage_filename_is_skipped():
    sources = {"url": "https://cdn.test/123.jar", "name": "patches-sources.jar"}
    runtime = {"url": "https://cdn.test/456.jar", "name": "patches.jar"}
    assert choose_patch_bundle([sources, runtime]) == runtime


def test_malformed_asset_url_keeps_valid_sibling_in_history(tmp_path):
    source = "https://github.com/owner/demo"
    good = "https://example.test/patches.rvp"
    release = {"tag_name": "v1", "assets": [
        {"browser_download_url": "https://[broken"}, {"browser_download_url": good},
    ]}
    registry = save_history(tmp_path, {"demo": {"patches": source}}, {source: [release]})
    row, = registry.values()
    assert db.read_json(tmp_path / row["cache_path"])["download_url"] == good


def test_encoded_bundle_and_signature_keep_original_urls_in_history(tmp_path):
    source = "https://github.com/owner/demo"
    url = "https://example.test/patches%2Empp"
    signature = "https://cdn.example.test/patches.mpp%2Easc"
    assets = [url, "https://example.test/other.jar", signature, "https://cdn.example.test/other.asc"]
    release = {"tag_name": "v1", "assets": [{"url": asset} for asset in assets]}
    rows = save_history(tmp_path, {"demo": {"patches": source}}, {source: [release]})
    row, = rows.values()
    bundle = db.read_json(tmp_path / row["cache_path"])
    assert bundle["download_url"] == url
    assert bundle["bundle_type"] == "Morphe:V1"
    assert bundle["signature_download_url"] == signature


@pytest.mark.parametrize("other", ["integration.apk", "patches-sources.jar", "SHA256SUMS"])
@pytest.mark.parametrize("opaque_urls", [False, True])
def test_bundle_does_not_inherit_another_assets_signature(other, opaque_urls):
    names = ["patches.rvp", other, other + ".asc"]
    assets = [
        {"url": "https://example.test/" + (str(index) if opaque_urls else name), "name": name}
        for index, name in enumerate(names)
    ]
    if not opaque_urls:
        assets[1]["name"] = "Additional release file"
    assert artifact_signature(assets[0]["url"], assets) is None


@pytest.mark.parametrize(
    "signature",
    ["integrations.apk.asc", "previous-patches.rvp.asc", "notes.json.asc", "archive.7z.asc"],
)
def test_orphan_signature_for_a_named_artifact_is_not_assigned_to_another(signature):
    artifact = "https://example.test/patches.rvp"
    assert artifact_signature(artifact, [artifact, "https://example.test/" + signature]) is None


@pytest.mark.parametrize("current, previous", [
    ("2.0", "1.9"), ("v2", "v1"), ("v2-beta", "v1-beta"), ("v2+build", "v1+build"),
])
def test_version_in_signature_must_match_the_selected_bundle(current, previous):
    artifact = f"https://cdn.test/patches-{current}.rvp"
    matching_signature = f"https://cdn.test/patches-{current}.asc"
    previous_signature = f"https://cdn.test/patches-{previous}.asc"
    assert artifact_signature(artifact, [artifact, matching_signature]) == matching_signature
    assert artifact_signature(artifact, [artifact, previous_signature]) is None


@pytest.mark.parametrize("current, previous", [
    ("2.0", "1.9"), ("v2", "v1"), ("2.0-dev.1", "1.9-dev.1"), ("v2+build", "v1+build"),
])
def test_versioned_signature_path_takes_precedence_over_display_name(current, previous):
    bundle = f"https://cdn.test/patches-{current}.rvp"
    apk = f"https://cdn.test/integrations-{current}.apk"
    signature = {
        "url": f"https://cdn.test/patches-{current}.asc",
        "name": f"integrations-{current}.asc",
    }
    assets = [bundle, apk, signature]
    assert artifact_signature(bundle, assets) == signature["url"]
    assert artifact_signature(apk, assets) is None

    old_signature = {
        "url": f"https://cdn.test/patches-{previous}.asc",
        "name": f"patches-{current}.asc",
    }
    assert artifact_signature(bundle, [bundle, old_signature]) is None


@pytest.mark.parametrize("signed_extension", ["", ".rvp"])
def test_versioned_bundle_path_takes_precedence_over_stale_display_name(signed_extension):
    bundle = {"url": "https://cdn.test/patches-2.0.rvp", "name": "patches-1.9.rvp"}
    for version in ("1.9", "2.0"):
        signature = f"https://signatures.test/patches-{version}{signed_extension}.asc"
        assert artifact_signature(bundle["url"], [bundle, signature]) == (
            signature if version == "2.0" else None
        )


def test_display_name_can_pair_a_signature_for_the_same_version():
    bundle = {"url": "https://cdn.test/download-v2.0.rvp", "name": "patches-2.0.rvp"}
    signature = "https://signatures.test/patches-2.0.rvp.asc"
    assert artifact_signature(bundle["url"], [bundle, signature]) == signature


def test_single_signature_can_name_the_versioned_bundle_stem():
    artifact = "https://cdn.test/patches-1.0.Final.rvp"
    signature = "https://cdn.test/patches-1.0.Final.asc"
    assert artifact_signature(artifact, [artifact, signature]) == signature


@pytest.mark.parametrize("storage", [False, True])
def test_distinct_bundle_and_apk_stems_pair_with_their_signatures(tmp_path, storage):
    names = ("patches-2.0.rvp", "integrations-2.0.apk", "patches-2.0.asc", "integrations-2.0.asc")
    assets = [
        {"name": name, "url": f"https://cdn.test/{i if storage else name}"}
        for i, name in enumerate(names)
    ]
    _, apk, patch_sig, apk_sig = assets
    assert artifact_signature(apk["url"], assets) == apk_sig["url"]
    source = "https://github.com/owner/demo"
    release = {"tag_name": "v2", "assets": assets}
    registry = save_history(tmp_path, {"demo": {"patches": source}}, {source: [release]})
    row, = registry.values()
    assert db.read_json(tmp_path / row["cache_path"])["signature_download_url"] == patch_sig["url"]


@pytest.mark.parametrize("other", ["notes.txt", "patches.txt"])
@pytest.mark.parametrize("storage", [False, True])
def test_signature_for_a_sibling_stem_is_never_assigned_to_the_bundle(other, storage):
    signature = other.removesuffix(".txt") + ".asc"
    assets = [
        {"name": name, "url": f"https://cdn.test/{i if storage else name}"}
        for i, name in enumerate(("patches.rvp", other, signature))
    ]
    assert artifact_signature(assets[0]["url"], assets) is None


def test_signature_fallback_honors_provider_filenames_on_storage_urls():
    artifact = {"url": "https://example.test/123.rvp", "name": "patches.rvp"}
    signature = {"url": "https://example.test/signature.asc", "name": "patches.rvp.asc"}
    assert artifact_signature(artifact["url"], [artifact, signature]) == signature["url"]
    signature["name"] = "integrations.apk.asc"
    assert artifact_signature(artifact["url"], [artifact, signature]) is None


@pytest.mark.parametrize("patch_sig_path", ["789.asc", "asset.789.asc"])
def test_provider_filenames_pair_signatures_for_multiple_storage_urls(patch_sig_path):
    def asset(storage, name):
        return {"url": "https://example.test/" + storage, "name": name}

    patch = asset("123.rvp", "patches.rvp")
    apk = asset("456.apk", "integrations.apk")
    patch_sig = asset(patch_sig_path, "patches.rvp.asc")
    apk_sig = asset("987.asc", "integrations.apk.asc")
    files = [patch, apk, apk_sig, patch_sig]
    assert artifact_signature(patch["url"], files) == patch_sig["url"]
    assert artifact_signature(apk["url"], files) == apk_sig["url"]
    assert artifact_signature(patch["url"], [*files, asset("other.rvp", "patches.rvp")]) is None
    assert artifact_signature(patch["url"], [*files, asset("other.asc", "patches.rvp.asc")]) is None
    misleading = asset("integrations.apk.asc", "patches.rvp.asc")
    assert artifact_signature(patch["url"], [patch, apk, misleading]) is None
    sums = asset("SHA256SUMS", "Release checksums")
    checksum_sig = asset("SHA256SUMS.asc", "patches.rvp.asc")
    assert artifact_signature(patch["url"], [patch, sums, checksum_sig]) is None


def test_signatures_match_encoded_paths_without_merging_distinct_directories():
    root = "https://cdn.test/"
    nested = root + "arm/v7/%70atches%2Ervp"
    escaped = root + "arm%2fv7/patches.rvp"
    nested_sig = root + "arm/v7/patches.rvp%2Easc?token=1"
    escaped_sig = root + "arm%2Fv7/patches.rvp.asc?token=2"
    assets = [escaped, nested, escaped_sig, nested_sig]
    assert artifact_signature(nested, assets) == nested_sig
    assert artifact_signature(escaped, assets) == escaped_sig


@pytest.mark.parametrize(("scheme", "port"), [("https", 443), ("http", 80)])
def test_signature_query_disambiguates_artifacts_across_default_port_spellings(scheme, port):
    root = f"{scheme}://cdn.test"
    arm = root + "/patches.rvp?arch=arm"
    x86 = f"{root}:{port}/patches.rvp?arch=x86"
    signature = root + "/patches.rvp.asc?arch=x86"
    assets = [arm, x86, signature]
    assert artifact_signature(arm, assets) is None
    assert artifact_signature(x86, assets) == signature


def test_source_jar_on_same_download_path_keeps_its_own_signature():
    root = "https://cdn.test/patches.jar"
    runtime = {"url": root + "?variant=runtime", "name": "patches.jar"}
    sources = {"url": root + "?variant=sources", "name": "patches-sources.jar"}
    signature = root + ".asc?variant=sources"
    assert artifact_signature(runtime["url"], [runtime, sources, signature]) is None


def test_signatures_use_query_then_unique_names_and_single_bundle_fallback():
    url = "https://example.test/patches.rvp?arch=arm"
    other = "https://example.test/patches.rvp?arch=x86"
    assets = [
        {"url": item, "name": ""}
        for item in [
            url,
            other,
            url.replace(".rvp?", ".rvp.asc?"),
            other.replace(".rvp?", ".rvp.asc?"),
        ]
    ]
    assert artifact_signature(url, assets) == url.replace(".rvp?", ".rvp.asc?")
    ambiguous = [*assets[:2], {"url": "https://example.test/patches.rvp.asc", "name": ""}]
    assert artifact_signature(url, ambiguous) is None
    named = [
        {"url": "https://example.test/download/123", "name": "patches.rvp"},
        {"url": "https://example.test/download/124", "name": "patches.rvp.asc"},
    ]
    assert artifact_signature(named[0]["url"], named) == named[1]["url"]
    arbitrary = [
        {"url": url, "name": ""},
        {"url": "https://example.test/signature.asc", "name": ""},
    ]
    assert artifact_signature(url, arbitrary) == arbitrary[1]["url"]
    assert artifact_signature(url, [*arbitrary, {"url": "https://example.test/other.asc"}]) is None
    duplicate = [*named, {"url": "https://example.test/download/125", "name": "patches.rvp.asc"}]
    assert artifact_signature(named[0]["url"], duplicate) is None


@pytest.mark.parametrize(
    "date",
    [
        "2026-10-09T00:00:00.123456Z",
        "2026-10-09T01:00:00.987+01:00",
    ],
)
@pytest.mark.parametrize("extension", ["rvp", "mpp", "jar"])
def test_extensionless_assets_survive_discovery_history_and_restore(
    tmp_path, monkeypatch, extension, date
):
    fixture(tmp_path, verified=False)
    inventory = db.read_json(tmp_path / "config/sources.json")
    release = {
        "tag_name": "v5",
        "prerelease": False,
        "published_at": date,
        "html_url": "https://github.com/owner/demo/releases/tag/v5",
        "assets": {
            "links": [
                {"name": "patches." + extension, "direct_asset_url": "https://example.test/123"},
                {"name": "patches." + extension + ".asc", "url": "https://example.test/124"},
            ]
        },
    }
    monkeypatch.setattr(discovery, "RELEASE_REQUESTS", {})
    monkeypatch.setattr(discovery, "RELEASE_CACHE", {})
    monkeypatch.setattr(discovery, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(discovery, "PATCH_BUNDLES_DIR", tmp_path / "internal/cache/bundles")
    monkeypatch.setattr(discovery, "BUNDLE_METADATA", {})
    monkeypatch.setattr(discovery, "DISCOVERY_STATUS", {})
    monkeypatch.setattr(discovery, "DISABLED_ALIASES", set())

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[release]))
        ) as client:
            assert await discovery.fetch_release_data(
                client, "demo-stable", inventory["demo-stable"]
            )

    asyncio.run(run())
    channel_dir = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    channel_raw = channel_dir / "demo-stable-patches-bundle.json"
    assert db.read_json(channel_raw)["release_url"] == release["html_url"]
    registry = save_history(tmp_path, inventory, {"https://github.com/owner/demo": [release]})
    archived, = registry.values()
    archived_bundle = db.read_json(tmp_path / archived["cache_path"])
    assert archived_bundle["release_url"] == release["html_url"]
    BUNDLE_VALIDATOR.validate(archived_bundle)
    manifest = db.build_database(tmp_path, restore=False)
    _, bundles = snapshot(tmp_path, manifest)
    current = next(row for row in bundles if row["version"] == "v5")
    assert "stable" in current["channels"]
    assert (
        current["bundle_type"]
        == {"rvp": "ReVanced:v22", "mpp": "Morphe:V1", "jar": "ReVanced:v21"}[extension]
    )
    assert current["signature_download_url"] == "https://example.test/124"
    assert current["created_at"] == release["published_at"]
    raw_path = (
        tmp_path / "internal/cache/bundles/demo-patch-bundles/demo-stable-patches-bundle.json"
    )
    raw_path.unlink()
    db.restore_catalog_cache(tmp_path)
    restored = json.loads(raw_path.read_text())
    assert restored["release_url"] == release["html_url"]
    BUNDLE_VALIDATOR.validate(restored)
    assert restored["bundle_type"] == current["bundle_type"]
    assert restored["created_at"] == date
    regenerated = next(
        row
        for row in snapshot(tmp_path, db.build_database(tmp_path))[1]
        if row["id"] == current["id"]
    )
    assert regenerated["bundle_type"] == current["bundle_type"]
    assert regenerated["created_at"] == date


def test_latest_flags_rank_history_separately_without_changing_channel_pointers(tmp_path):
    fixture(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")
    save_history(
        tmp_path,
        inventory,
        {
            "https://github.com/owner/demo": [
                {
                    "tag_name": "v1",
                    "created_at": "2026-01-01T00:00:00Z",
                    "assets": [{"browser_download_url": "https://example.test/demo.rvp"}],
                },
                {
                    "tag_name": "v2",
                    "published_at": "2026-01-03T00:00:00Z",
                    "assets": [{"browser_download_url": "https://example.test/v2.rvp"}],
                },
                {
                    "tag_name": "v3-dev",
                    "published_at": "2026-01-04T00:00:00Z",
                    "prerelease": True,
                    "assets": [{"browser_download_url": "https://example.test/v3.mpp"}],
                },
            ]
        },
    )
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path))
    assert {row["version"] for row in bundles if row["is_latest"]} == {"v2", "v3-dev"}
    assert next(row for row in bundles if row["version"] == "v1")["channels"] == [
        "latest",
        "stable",
    ]


def test_statistics_use_the_same_collation_as_text_ranges(tmp_path):
    from scripts.catalog_statistics import patch_statistics

    rows = [
        {"id": str(i), "legacy_id": i, "bundle_id": "bundle", "name": name}
        for i, name in enumerate(["a", "Z", "AAAD Premium"], 1)
    ]
    result = patch_statistics(rows, {"bundle": {"legacy_id": 1}})
    assert result["aggregate"]["min"]["name"] == "a"
    assert result["aggregate"]["max"]["name"] == "Z"
    assert text_key("a") < text_key("AAAD Premium") < text_key("b")
    assert text_key("Z", "C") < text_key("a", "C")
    assert text_key("\U0001f600", "C") < text_key("\U0001f601", "C")


def test_collation_matches_native_strcoll_backward_runs_and_combining_marks():
    # Native strcoll with the pinned glibc 2.36 LC_COLLATE data; strxfrm
    # produces a different order for backward runs followed by letters.
    expected = [
        "00_a",
        "00a",
        "0!a",
        "0_a",
        "0_a_",
        "0_A",
        "0..a.",
        "0._a",
        "0a",
        "0a ",
        "0\u0301_a",
        "0_\u0301a",
        "0\u0306\u0301a",
        "0\u0301\u0306a",
        "a-b",
        "ab",
    ]
    assert sorted(reversed(expected), key=text_key) == expected

    from scripts.catalog_statistics import patch_statistics

    rows = [
        {"id": str(i), "legacy_id": i, "bundle_id": "bundle", "name": name}
        for i, name in enumerate(["0a", "0_a"], 1)
    ]
    result = patch_statistics(rows, {"bundle": {"legacy_id": 1}})
    assert result["aggregate"]["min"]["name"] == "0_a"
    assert result["aggregate"]["max"]["name"] == "0a"


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["first.rvp", "second.rvp"], "first.rvp"),
        (["first.rvp", "second.mpp"], "first.rvp"),
        (["first.mpp", "second.rvp"], "first.mpp"),
        (["first.jar", "second.rvp"], "second.rvp"),
        (["first.jar", "second.jar"], "first.jar"),
    ],
)
def test_multi_asset_selection_agrees_across_current_history_and_catalog(
    tmp_path, monkeypatch, names, expected
):
    fixture(tmp_path, verified=False)
    inventory = db.read_json(tmp_path / "config/sources.json")
    release = {
        "tag_name": "v5",
        "prerelease": False,
        "published_at": "2026-10-09T00:00:00Z",
        "assets": [
            {"browser_download_url": "https://example.test/" + name}
            for name in [*names, expected + ".asc"]
        ],
    }
    monkeypatch.setattr(discovery, "RELEASE_REQUESTS", {})
    monkeypatch.setattr(discovery, "RELEASE_CACHE", {})
    monkeypatch.setattr(discovery, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(discovery, "PATCH_BUNDLES_DIR", tmp_path / "internal/cache/bundles")
    monkeypatch.setattr(discovery, "BUNDLE_METADATA", {})
    monkeypatch.setattr(discovery, "DISCOVERY_STATUS", {})
    monkeypatch.setattr(discovery, "DISABLED_ALIASES", set())

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[release]))
        ) as client:
            assert await discovery.fetch_release_data(
                client, "demo-stable", inventory["demo-stable"]
            )

    asyncio.run(run())
    registry = save_history(tmp_path, inventory, {"https://github.com/owner/demo": [release]})
    assert len(registry) == 1
    raw = db.read_json(tmp_path / next(iter(registry.values()))["cache_path"])
    assert (raw.get("download_url") or raw["patches"]["url"]) == "https://example.test/" + expected
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    selected = [row for row in bundles if row["version"] == "v5"]
    assert len(selected) == 1
    assert selected[0]["download_url"] == "https://example.test/" + expected
    assert selected[0]["signature_download_url"] == "https://example.test/" + expected + ".asc"
    assert selected[0]["is_latest"]


def test_history_replaces_previous_asset_input_but_preserves_published_versions(tmp_path):
    fixture(tmp_path, verified=False)
    inventory = db.read_json(tmp_path / "config/sources.json")
    release = {
        "tag_name": "v5",
        "published_at": "2026-10-09T00:00:00Z",
        "assets": [{"browser_download_url": "https://example.test/old.rvp"}],
    }
    releases = {"https://github.com/owner/demo": [release]}
    save_history(tmp_path, inventory, releases)
    db.build_database(tmp_path, restore=False)
    release["assets"] = [
        {"browser_download_url": "https://example.test/new.rvp"},
        {"browser_download_url": "https://example.test/old.rvp"},
    ]
    registry = save_history(tmp_path, inventory, releases)
    assert len(registry) == 1
    raw = db.read_json(tmp_path / next(iter(registry.values()))["cache_path"])
    assert raw["download_url"] == "https://example.test/new.rvp"
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    v5 = [row for row in bundles if row["version"] == "v5"]
    assert [row["download_url"] for row in v5] == ["https://example.test/new.rvp"]
    assert [row["download_url"] for row in v5 if row["is_latest"]] == [
        "https://example.test/new.rvp"
    ]


@pytest.mark.parametrize("prerelease", [False, True])
def test_fresh_runner_preserves_selected_asset_and_allows_rediscovery(tmp_path, prerelease):
    original = tmp_path / "original"
    fixture(original, verified=False)
    inventory = db.read_json(original / "config/sources.json")
    source = "https://github.com/owner/demo"

    def history_key(url):
        value = json.dumps([source, "v5", url], separators=(",", ":"))
        return hashlib.sha256(value.encode()).hexdigest()

    # Put the obsolete asset first in restored hash order to expose tie bugs.
    urls = sorted((f"https://example.test/bundle{i}.rvp" for i in range(10)), key=history_key)
    old, selected = urls[0], urls[-1]
    release = {
        "tag_name": "v5",
        "published_at": "2026-10-09T00:00:00Z",
        "prerelease": prerelease,
        "assets": [{"browser_download_url": old}],
    }
    releases = {source: [release]}
    save_history(original, inventory, releases)
    db.build_database(original, restore=False)
    release["assets"] = [{"browser_download_url": url} for url in (selected, old)]
    save_history(original, inventory, releases)
    db.build_database(original, restore=False)

    fresh = tmp_path / "fresh"
    for directory in ("config", "database"):
        shutil.copytree(original / directory, fresh / directory)
    _, bundles = snapshot(fresh, db.build_database(fresh))
    v5 = [row for row in bundles if row["version"] == "v5"]
    assert {row["download_url"] for row in v5} == {selected}
    assert [row["download_url"] for row in v5 if row["is_latest"]] == [selected]

    # A successful later refresh can choose the previously retained asset again.
    release["assets"].reverse()
    save_history(fresh, inventory, releases)
    _, bundles = snapshot(fresh, db.build_database(fresh, restore=False))
    assert [
        row["download_url"] for row in bundles if row["version"] == "v5" and row["is_latest"]
    ] == [old]


def test_release_dates_follow_provider_semantics():
    earlier_created = {"created_at": "2026-01-01T00:00:00Z", "published_at": "2026-03-01T00:00:00Z"}
    later_created = {"created_at": "2026-02-01T00:00:00Z", "published_at": "2026-02-01T00:00:00Z"}
    assert discovery._release_sort_time(earlier_created) < discovery._release_sort_time(
        later_created
    )
    assert discovery._release_time(earlier_created) == earlier_created["created_at"]
    gitlab = {**earlier_created, "released_at": "2026-04-01T00:00:00Z"}
    assert discovery._release_time(gitlab) == gitlab["released_at"]
