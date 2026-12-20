import json
import shutil

import pytest
from test_cloudflare_catalog import SOURCE, MemoryCloud, catalog, release
from test_generate_database import db, fixture, write

from scripts import cloudflare_catalog as cloud
from scripts.notify_catalog_update import messages
from scripts.refresh_issues import extraction_issues, read_issues, record_issue
from scripts.release_archive import reconcile_archive
from scripts.source_cleanup import clean_inputs

KEPT = "https://github.com/owner/kept"


def test_retained_morphe_export_cannot_restore_private_compatibility(tmp_path):
    from scripts.source_cleanup import filter_records

    fixture(tmp_path)
    records = {
        ("source", "demo"): {"url": "https://github.com/owner/demo", "enabled": True},
        ("bundle", "b"): {"source_id": "demo", "bundle_type": "Morphe:V1"},
        ("patch", "b:0"): {"name": None, "bundle_id": "b", "packages": []},
        ("patch_package", "1:1"): {"patch_id": "b:0", "package_fk": 1},
        ("package", "1"): {"name": "com.helper.only", "id": 1},
    }
    result = filter_records(tmp_path, records)
    assert set(result) == {("source", "demo"), ("bundle", "b")}


def paired_catalog(root):
    original = fixture(root)
    inventory = db.read_json(root / "config/sources.json")
    inventory["kept-stable"] = {"patches": KEPT}
    write(root / "config/sources.json", inventory)
    kept = original.parent / "kept-patch-bundles"
    kept.mkdir()
    for path in original.glob("demo-stable-*.json"):
        shutil.copyfile(path, kept / path.name.replace("demo-stable", "kept-stable"))
    for channel in ("latest", "stable"):
        path = original / f"demo-{channel}-patches-list.json"
        payload = db.read_json(path)
        payload["patches"][0]["compatiblePackages"]["com.only"] = ["1"]
        write(path, payload)
        status_path = original / f"demo-{channel}-extraction.json"
        status = db.read_json(status_path)
        status["patch_list_hash"] = db.digest(path.read_bytes())
        write(status_path, status)
    write(
        root / "database/app-metadata.json",
        {
            "apps": {
                "com.video": {"app_name": "Shared"},
                "com.only": {"app_name": "Exclusive"},
            }
        },
    )
    reconcile_archive(
        root,
        inventory,
        {SOURCE: [release(1)], KEPT: [release(2)], "https://gitlab.com/team/empty": []},
    )
    return db.build_database(root)


def remove_demo(root):
    inventory = db.read_json(root / "config/sources.json")
    inventory = {key: row for key, row in inventory.items() if not key.startswith("demo-")}
    write(root / "config/sources.json", inventory)
    return db.build_database(root)


@pytest.mark.parametrize("removed_input_missing", [False, True])
def test_cleanup_preserves_recovery_files_for_retained_channel(tmp_path, removed_input_missing):
    folder = fixture(tmp_path)
    db.build_database(tmp_path)
    inventory_path = tmp_path / "config/sources.json"
    inventory = db.read_json(inventory_path)
    del inventory["demo-stable"]
    write(inventory_path, inventory)
    removed = folder / "demo-stable-patches-bundle.json"
    for suffix in (".json", "-patches.json", "-bundle.json"):
        shutil.copyfile(removed, folder / ("demo-stable" + suffix))
    if removed_input_missing:
        removed.unlink()
    raw = folder / "demo-latest-patches-bundle.json"
    raw.unlink()
    proof = folder / "demo-latest-extraction.json"
    patches = folder / "demo-latest-patches-list.json"
    retained = {path: path.read_bytes() for path in (proof, patches)}

    clean_inputs(tmp_path)

    for path, data in retained.items():
        assert path.read_bytes() == data
    assert not list(folder.glob("demo-stable*.json"))
    db.restore_catalog_cache(tmp_path)
    assert db.read_json(raw)["version"] == "v1"


@pytest.mark.parametrize("operation", ["cleanup", "discovery", "policy"])
@pytest.mark.parametrize("kept_source", [
    "https://api.github.com/repos/owner/demo",
    "https://gitlab.com/api/v4/projects/team%2Fempty/releases",
])
def test_removed_custom_host_does_not_block_other_sources(tmp_path, operation, kept_source):
    from scripts.release_history import save_history
    from scripts.source_policy import write_extraction_policy

    fixture(tmp_path)
    cache = tmp_path / "internal/cache"
    registry = {}
    for alias, source in (
        ("kept", kept_source),
        ("removed", "https://retired.example/owner/old"),
    ):
        path = cache / "history" / f"{alias}-patch-bundles" / f"{alias}-stable-patches-bundle.json"
        write(path, {"version": "v1", "download_url": f"https://assets.test/{alias}.rvp"})
        registry[f"{alias}-stable"] = {
            "patches": source, "cache_path": path.relative_to(tmp_path).as_posix(),
        }
    registry_path = cache / "history/sources.json"
    write(registry_path, registry)
    issues = cache / "refresh-issues.json"
    write(issues, [{"source": row["patches"]} for row in registry.values()])
    if operation == "policy":
        assert write_extraction_policy(tmp_path) == {"removed-patch-bundles"}
    elif operation == "discovery":
        inventory = db.read_json(tmp_path / "config/sources.json")
        assert set(save_history(tmp_path, inventory, {})) == {"kept-stable"}
    else:
        clean_inputs(tmp_path)
        assert set(db.read_json(registry_path)) == {"kept-stable"}
        assert db.read_json(issues) == [{"source": registry["kept-stable"]["patches"]}]
        assert (tmp_path / registry["kept-stable"]["cache_path"]).exists()
        assert not (tmp_path / registry["removed-stable"]["cache_path"]).exists()


def test_interrupted_source_removal_recovers_both_history_indexes(tmp_path, monkeypatch):
    from scripts import history_files

    fixture(tmp_path)
    history = tmp_path / "internal/cache/history"
    removed = "https://github.com/owner/removed"
    sources = {"demo": SOURCE, "removed": removed}
    registry = {
        alias: {
            "patches": url,
            "cache_path": (
                f"internal/cache/history/{alias}-patch-bundles/{alias}-patches-bundle.json"
            ),
        }
        for alias, url in sources.items()
    }
    write(history / "sources.json", registry)
    write(history / "releases.json", {url: {"v1": False} for url in sources.values()})
    atomic_write = history_files.atomic_write

    def interrupt(path, data):
        if path == history / "releases.json":
            raise OSError("simulated interruption")
        atomic_write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(history_files, "atomic_write", interrupt)
        with pytest.raises(OSError, match="simulated interruption"):
            clean_inputs(tmp_path)

    assert history_files.read_index(history / "sources.json") == {"demo": registry["demo"]}
    assert history_files.read_index(history / "releases.json") == {SOURCE: {"v1": False}}


def test_cleanup_uses_case_insensitive_source_identity_for_purge_markers(tmp_path):
    fixture(tmp_path)
    cache = tmp_path / "internal/cache"
    marker = cache / "source-removals.json"
    archive = cache / "history/archive.json"
    configured = "https://github.com/Owner/Demo"
    removed = "https://github.com/Owner/Removed"
    write(archive, {"sources": {configured: {}, removed: {}}, "releases": {}})
    write(marker, [configured.upper(), removed.upper()])

    clean_inputs(tmp_path)
    assert db.read_json(marker) == [removed.lower()]
    assert set(db.read_json(archive)["sources"]) == {configured}

    write(marker, [configured.upper()])
    clean_inputs(tmp_path)
    assert not marker.exists()


def test_cleanup_retains_official_history_pages_only_for_configured_sources(tmp_path):
    from scripts import reseam_api, revanced_api

    write(tmp_path / "config/git-hosts.json", {"git.reseam.app": "gitea"})
    sources = tmp_path / "config/sources.json"
    write(sources, {
        "revanced": {"patches": revanced_api.OFFICIAL_SOURCE.lower()},
        "reseam": {"patches": reseam_api.OFFICIAL_SOURCE},
    })
    cache = tmp_path / "internal/cache"
    urls = [revanced_api.HISTORY_URL, reseam_api.HISTORY_URL]
    rows = {url: {"etag": "saved", "releases": []} for url in urls}
    aggregate = cache / "release_cache.json"
    write(aggregate, rows)
    pages = [cache / "release-pages" / f"{i}.json" for i in range(len(urls))]
    for path, url in zip(pages, urls, strict=True):
        write(path, {url: rows[url]})

    clean_inputs(tmp_path)
    assert db.read_json(aggregate) == rows
    assert all(path.is_file() for path in pages)

    write(sources, {"revanced": {"patches": revanced_api.OFFICIAL_SOURCE.lower()}})
    clean_inputs(tmp_path)
    assert db.read_json(aggregate) == {urls[0]: rows[urls[0]]}
    assert pages[0].exists()
    assert not pages[1].exists()


@pytest.mark.parametrize("removed_route", ["named", "numeric"])
@pytest.mark.parametrize("page_suffix", ["", "/cursor/older"])
def test_cleanup_follows_numeric_page_links_and_discards_unreadable_cache(
    tmp_path, removed_route, page_suffix
):
    from scripts.git_hosts import endpoint

    fixture(tmp_path)
    first = endpoint("https://gitlab.com/team/empty", root=tmp_path)
    second = "https://GITLAB.COM:443/api/v4/projects/123/releases?page=2"
    third = "https://gitlab.com/api/v4/projects/123/releases?page=3"
    removed_numeric = second.replace("/123/", "/456/")
    removed_named = first.replace("team%2Fempty", "team%2Fremoved") + "?page=4"
    removed_named = removed_named.replace("/releases?", f"/releases{page_suffix}?")
    removed_numeric = removed_numeric.replace("/releases?", f"/releases{page_suffix}?")
    pages = tmp_path / "internal/cache/release-pages"
    for name, url, following in [
        ("a", third, removed_named if removed_route == "named" else removed_numeric),
        ("b", second, third),
        ("c", first, second),
        ("d", removed_numeric, None),
        ("e", removed_named, None),
    ]:
        entry = {"etag": "saved", "releases": [], "next_url": following}
        write(pages / (name + ".json"), {url: entry})
    broken = pages / "broken.json"
    broken.write_bytes(b"{")

    clean_inputs(tmp_path)
    assert {path.stem for path in pages.glob("*.json")} == {"a", "b", "c"}


@pytest.mark.parametrize("damaged", ["invalid-release", "checksummed-continuation"])
def test_damaged_page_override_preserves_the_usable_aggregate_chain(tmp_path, damaged):
    from scripts.git_hosts import endpoint
    from scripts.release_cache import encode_page_entries

    fixture(tmp_path)
    first = endpoint("https://gitlab.com/team/empty", root=tmp_path)
    next_url = "https://gitlab.com/api/v4/projects/123/releases?page=2"
    cache = tmp_path / "internal/cache"
    pages = cache / "release-pages"
    primary = {"etag": "old", "releases": [], "next_url": next_url}
    write(cache / "release_cache.json", {first: primary})
    if damaged == "checksummed-continuation":
        override = encode_page_entries({first: dict(primary)})
        del override[first]["page"]["next_url"]
    else:
        override = {first: {"etag": "broken", "releases": [None]}}
    write(pages / "first.json", override)
    second = {next_url: {"etag": "second", "releases": [{"tag_name": "v1"}]}}
    write(pages / "second.json", second)

    clean_inputs(tmp_path)
    assert db.read_json(pages / "second.json") == second


def test_cleanup_matches_components_to_their_registered_folder(tmp_path):
    current = fixture(tmp_path)
    cache = current.parent.parent
    obsolete = current.parent / "retired-patch-bundles"
    other = current.parent / "empty-patch-bundles"
    history = cache / "history"
    first = history / "legacy-one-patch-bundles"
    second = history / "legacy-two-patch-bundles"
    registry = {}
    for folder, alias in ((first, "one-stable"), (second, "two-stable")):
        raw = folder / f"{alias}-patches-bundle.json"
        write(raw, {"version": "v1", "download_url": "https://example.test/old.rvp"})
        registry[alias] = {"patches": SOURCE, "cache_path": raw.relative_to(tmp_path).as_posix()}
    write(history / "sources.json", registry)
    # A copied input in a retired folder and copies inside another retained folder.
    misplaced = [
        obsolete / "demo-stable-patches-bundle.json",
        other / "demo-stable-extraction.json",
        second / "one-stable-patches-bundle.json",
        second / "one-stable-patches-list.json",
    ]
    for path in misplaced:
        write(path, {})
    clean_inputs(tmp_path)
    assert not obsolete.exists()
    assert not any(path.exists() for path in misplaced)
    assert (current / "demo-stable-extraction.json").is_file()
    assert all((tmp_path / row["cache_path"]).is_file() for row in registry.values())


@pytest.mark.parametrize("removed", [True, False])
def test_site_build_after_source_removal_or_disabling(tmp_path, monkeypatch, removed):
    monkeypatch.delenv("CATALOG_BACKEND", raising=False)
    first = paired_catalog(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")
    for alias in list(inventory):
        if alias.startswith("demo-"):
            if removed:
                del inventory[alias]
            else:
                inventory[alias]["disabled"] = True
    write(tmp_path / "config/sources.json", inventory)
    current = db.build_database(tmp_path)
    (tmp_path / "web").mkdir()
    (tmp_path / "shared").mkdir()
    (tmp_path / "web/index.html").write_text("Catalog")
    db.build_site(tmp_path)
    expected = [current["snapshot"]] if removed else [first["snapshot"], current["snapshot"]]
    assert db.read_json(tmp_path / "database/snapshot-history.json") == expected
    public = tmp_path / "site-dist/database"
    assert {path.name for path in (public / "snapshots").iterdir()} == {
        name.split("/")[-1] for name in expected
    }
    assert (tmp_path / "database" / first["snapshot"]).exists() == (not removed)
    assert db.read_json(public / "manifest.json") == current
    for name in current["files"]:
        assert (public / current["snapshot"] / name).is_file()


@pytest.mark.parametrize("deleted_before_failure", [True, False])
def test_interrupted_snapshot_cleanup_keeps_publication_registry_consistent(
    tmp_path, monkeypatch, deleted_before_failure
):
    from scripts import source_cleanup

    first = paired_catalog(tmp_path)
    remove_tree = source_cleanup.remove_tree

    def interrupt(root, path):
        if path == tmp_path / "database" / first["snapshot"]:
            if deleted_before_failure:
                remove_tree(root, path)
            raise RuntimeError("Snapshot deletion interrupted")
        remove_tree(root, path)

    monkeypatch.setattr(source_cleanup, "remove_tree", interrupt)
    with pytest.raises(RuntimeError, match="Snapshot deletion interrupted"):
        remove_demo(tmp_path)
    current = db.read_json(tmp_path / "database/manifest.json")
    assert db.read_json(tmp_path / "database/snapshot-history.json") == [current["snapshot"]]
    monkeypatch.setattr(source_cleanup, "remove_tree", remove_tree)
    source_cleanup.clean_snapshots(tmp_path)
    assert not (tmp_path / "database" / first["snapshot"]).exists()
    assert (tmp_path / "database" / current["snapshot"]).is_dir()
    assert db.read_json(tmp_path / "database/snapshot-history.json") == [current["snapshot"]]


def test_source_removal_purges_d1_r2_checkpoints_and_exclusive_apps(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    first = paired_catalog(tmp_path)
    memory.publish()
    original = memory.document(memory.active())
    old_records = memory.read_records(original)
    removed_bundles = {
        row["key"]
        for row in old_records
        if row["kind"] == "bundle"
        and row["data"]["source_id"]
        == next(
            row["key"]
            for row in old_records
            if row["kind"] == "source" and row["data"]["url"] == SOURCE
        )
    }
    removed_patches = {
        row["key"]
        for row in old_records
        if row["kind"] == "patch" and row["data"]["bundle_id"] in removed_bundles
    }
    memory.checkpoint()
    prefixes = []
    assert memory.s3 is not None
    paginator = memory.s3.get_paginator("list_objects_v2")
    paginate = paginator.paginate
    paginator.paginate = lambda **kw: prefixes.append(kw.get("Prefix")) or paginate(**kw)
    monkeypatch.setattr(memory.s3, "get_paginator", lambda name: paginator)
    memory.objects["checkpoints/latest.tgz"] = b"legacy"
    manifest = remove_demo(tmp_path)
    assert not (tmp_path / "database" / first["snapshot"]).exists()
    memory.publish()
    active = memory.active()
    document = memory.document(active)
    assert document["source_purge_pending"] is False
    assert None in prefixes and "checkpoints/" not in prefixes
    records = memory.read_records(document)
    assert not any(row["kind"] == "source" and row["data"]["url"] == SOURCE for row in records)
    assert not any(row["key"] in removed_bundles | removed_patches for row in records)
    apps = {row["key"]: row["data"] for row in records if row["kind"] == "app"}
    assert set(apps) == {"com.video"}
    assert apps["com.video"]["bundle_count"] == 1
    assert apps["com.video"]["app_name"] == "Shared"
    assert not any(
        row["kind"] == "history_release" and row["data"]["source_url"] == SOURCE for row in records
    )
    assert len(memory.sql("SELECT * FROM catalog_generations")) == 1
    assert all(row["to_seq"] is None for row in memory.sql("SELECT * FROM catalog_records"))
    from scripts.cloudflare_checkpoint import payloads, retained_keys

    assert set(memory.objects) == (
        {"objects/" + digest for digest in memory.object_digests(document)}
        | {active["manifest_key"]} | retained_keys(memory, tmp_path)
    )
    checkpoint = json.loads(memory.objects["checkpoints/latest.json"])
    for name, body in payloads(memory, tmp_path, checkpoint).items():
        if name != "database/ids.json":  # Numeric IDs remain reserved, never recycled.
            assert SOURCE.encode() not in body
            assert b"com.only" not in body
    assert (tmp_path / "database" / manifest["snapshot"]).exists()
    memory.restore_checkpoint()
    assert SOURCE not in db.read_json(tmp_path / "internal/cache/history/archive.json")["sources"]


def test_disabled_sources_and_alias_removal_keep_history(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    paired_catalog(tmp_path)
    memory.publish()
    inventory = db.read_json(tmp_path / "config/sources.json")
    inventory.pop("demo-latest")
    inventory["demo-stable"]["disabled"] = True
    write(tmp_path / "config/sources.json", inventory)
    db.build_database(tmp_path)
    memory.publish()
    records = memory.read_records(memory.document(memory.active()))
    source = next(
        row["data"] for row in records if row["kind"] == "source" and row["data"]["url"] == SOURCE
    )
    assert source["enabled"] is False
    assert any(
        row["kind"] == "history_release" and row["data"]["source_url"] == SOURCE for row in records
    )
    assert len(memory.sql("SELECT * FROM catalog_generations")) == 2


def test_interrupted_purge_retries_on_unchanged_publication(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    paired_catalog(tmp_path)
    memory.publish()
    remove_demo(tmp_path)
    delete = memory.s3.delete_objects
    monkeypatch.setattr(
        memory.s3,
        "delete_objects",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("Delete interrupted")),
    )
    with pytest.raises(RuntimeError, match="Delete interrupted"):
        memory.publish()
    assert memory.document(memory.active())["source_purge_pending"]
    monkeypatch.setattr(memory.s3, "delete_objects", delete)
    memory.publish()
    assert memory.document(memory.active())["source_purge_pending"] is False
    assert len(memory.sql("SELECT * FROM catalog_generations")) == 1


def test_partial_inventory_publishes_other_sources_without_losing_cached_data(
    tmp_path, monkeypatch
):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    paired_catalog(tmp_path)
    memory.publish()
    inventory = db.read_json(tmp_path / "config/sources.json")
    before = db.read_json(tmp_path / "internal/cache/history/archive.json")
    reconcile_archive(
        tmp_path, inventory, {KEPT: [release(3)], "https://gitlab.com/team/empty": []}
    )
    record_issue(tmp_path, SOURCE, "Release check", "HTTP 502")
    db.build_database(tmp_path)
    memory.publish()
    document = memory.document(memory.active())
    records = memory.read_records(document)
    assert document["complete"] is False
    assert any(
        row["kind"] == "history_release" and row["data"]["version"] == "v3" for row in records
    )
    after = db.read_json(tmp_path / "internal/cache/history/archive.json")
    assert {key: row for key, row in after["releases"].items() if row["source_url"] == SOURCE} == {
        key: row for key, row in before["releases"].items() if row["source_url"] == SOURCE
    }


def test_old_checkpoint_cleanup_keeps_disabled_sources(tmp_path):
    paired_catalog(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")
    inventory = {key: row for key, row in inventory.items() if not key.startswith("demo-")}
    inventory["kept-stable"]["disabled"] = True
    write(tmp_path / "config/sources.json", inventory)
    clean_inputs(tmp_path)
    archive = db.read_json(tmp_path / "internal/cache/history/archive.json")
    assert SOURCE not in archive["sources"]
    assert KEPT in archive["sources"]
    assert not (tmp_path / "internal/cache/bundles/demo-patch-bundles").exists()
    assert (tmp_path / "internal/cache/bundles/kept-patch-bundles").exists()


def test_discord_issues_are_last_deduplicated_and_notify_without_catalog_changes(tmp_path):
    record_issue(tmp_path, SOURCE, "Release check", "HTTP 404")
    record_issue(tmp_path, SOURCE, "Release check", "HTTP 404")
    record_issue(tmp_path, KEPT, "Release check", "HTTP 502")
    payloads = messages({}, {}, "https://example.test", read_issues(tmp_path))
    assert len(payloads) == 1
    fields = payloads[0]["embeds"][0]["fields"]
    assert fields[-1]["name"] == "Issues"
    assert "HTTP 404" in fields[-1]["value"] and "HTTP 502" in fields[-1]["value"]
    assert len(fields[-1]["value"].splitlines()) == 2
    assert payloads[0]["allowed_mentions"] == {"parse": []}


def test_issues_split_within_discord_limits_and_escape_provider_text():
    issues = [
        {
            "source": SOURCE,
            "phase": "Release check",
            "error": "**failure** " + "😀" * 400 + str(index),
        }
        for index in range(100)
    ]
    payloads = messages({}, {}, "https://example.test", issues)
    from scripts.notify_catalog_update import size

    for payload in payloads:
        embed = payload["embeds"][0]
        assert len(embed["fields"]) <= 25
        assert (
            size(embed["title"]) + sum(size(f["name"]) + size(f["value"]) for f in embed["fields"])
            <= 6000
        )
        assert all(size(field["value"]) <= 1024 for field in embed["fields"])
    assert "\\*\\*failure\\*\\*" in json.dumps(payloads).replace("\\\\", "\\")


def test_extraction_issues_only_report_attempts_from_current_run(tmp_path):
    folder = fixture(tmp_path)
    write(
        folder / "demo-stable-extraction.json",
        {
            "attempted_at": "2030-01-02T00:00:00Z",
            "version": "v1",
            "status": "download_failure",
        },
    )
    write(
        folder / "demo-latest-extraction.json",
        {
            "attempted_at": "2029-01-01T00:00:00Z",
            "version": "v0",
            "status": "runtime_failure",
        },
    )
    extraction_issues(tmp_path, "2030-01-01T00:00:00+00:00")
    rows = read_issues(tmp_path)
    assert len(rows) == 1 and rows[0]["error"] == "v1: download_failure"


@pytest.mark.parametrize("failure", [
    404, 502, "timeout", "malformed_asset", "malformed_links", "non_object_asset",
    "missing_asset_url", "relative_asset_url", "invalid_port", "port_out_of_range",
    "missing_identity", "unencodable_notes", "invalid_page_url", "decoder_depth",
])
def test_discovery_reports_provider_errors_and_continues(tmp_path, monkeypatch, failure):
    import asyncio

    import httpx

    from scripts import discover_releases as discovery

    bad = "https://github.com/owner/bad"
    good = "https://github.com/owner/good"
    inventory = {"bad-stable": {"patches": bad}, "good-stable": {"patches": good}}
    write(tmp_path / "config/sources.json", inventory)
    reconcile_archive(tmp_path, inventory, {bad: [release(1)], good: [release(2)]})
    previous = db.read_json(tmp_path / "internal/cache/history/archive.json")

    def handle(request):
        if "/owner/bad/" in request.url.path:
            if failure == "timeout":
                raise httpx.ReadTimeout("upstream timeout", request=request)
            malformed_urls = {
                "malformed_asset": "https://[invalid/patch.rvp",
                "invalid_port": "https://example.test:invalid/patch.rvp",
                "port_out_of_range": "https://example.test:65536/patch.rvp",
            }
            if failure in malformed_urls:
                asset = {"browser_download_url": malformed_urls[failure]}
                return httpx.Response(200, json=[release(3, assets=[asset])])
            if failure == "malformed_links":
                return httpx.Response(200, json=[release(3, assets={"links": "invalid"})])
            if failure in {"missing_asset_url", "relative_asset_url"}:
                asset = {"url": "/patch.rvp"} if failure == "relative_asset_url" else {}
                return httpx.Response(200, json=[release(3, assets=[asset])])
            if failure == "decoder_depth":
                def too_deep():
                    raise RecursionError("JSON nesting exceeds the decoder limit")

                response = httpx.Response(200)
                monkeypatch.setattr(response, "json", too_deep)
                return response
            if failure == "non_object_asset":
                return httpx.Response(200, json=[release(3, assets=[None])])
            if failure == "unencodable_notes":
                row = {**release(3), "body": "notes ending in an incomplete pair: \ud800"}
                return httpx.Response(200, content=json.dumps([row]).encode("ascii"))
            if failure == "invalid_page_url":
                return httpx.Response(200, json=[release(3)], headers={
                    "Link": '<?cursor=bad\x01cursor>; rel="next"',
                })
            if failure == "missing_identity":
                return httpx.Response(200, json=[{"body": "Invalid release"}])
            return httpx.Response(failure)
        return httpx.Response(200, json=[release(3)])

    monkeypatch.setattr(discovery, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(discovery, "PATCH_BUNDLES_DIR", tmp_path / "internal/cache/bundles")
    monkeypatch.setattr(
        discovery, "METADATA_PATH", tmp_path / "internal/cache/bundle-run-metadata.json"
    )
    monkeypatch.setattr(
        discovery, "RELEASE_CACHE_FILE", tmp_path / "internal/cache/release_cache.json"
    )
    monkeypatch.setattr(discovery, "_load_sources_sync", lambda: inventory)
    monkeypatch.setattr(discovery, "MAX_RETRIES", 1)
    monkeypatch.setattr(discovery, "RELEASE_CACHE", {})
    monkeypatch.setattr(discovery, "METADATA_LOCK", asyncio.Lock())
    monkeypatch.setattr(discovery, "RELEASE_CACHE_LOCK", asyncio.Lock())
    monkeypatch.setattr(discovery, "HTTP_SEMAPHORE", asyncio.Semaphore(4))
    monkeypatch.setattr(
        discovery,
        "AsyncClient",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs),
    )
    assert asyncio.run(discovery.main()) == 0
    saved = db.read_json(tmp_path / "internal/cache/history/archive.json")
    assert saved["sources"][bad]["status"] == "incomplete"
    assert saved["sources"][good]["status"] == "complete"
    assert next(row for row in saved["releases"].values() if row["source_url"] == bad) == next(
        row for row in previous["releases"].values() if row["source_url"] == bad
    )
    rows = read_issues(tmp_path)
    assert len(rows) == 1
    expected = (
        "ReadTimeout"
        if failure == "timeout"
        else "Invalid upstream release data"
        if isinstance(failure, str)
        else f"HTTP {failure}"
    )
    assert rows[0]["error"] == expected


def test_stale_error_cannot_authorize_a_new_incomplete_inventory(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    record_issue(tmp_path, SOURCE, "Release check", "HTTP 502")
    inventory = db.read_json(tmp_path / "config/sources.json")
    reconcile_archive(tmp_path, inventory, {"https://gitlab.com/team/empty": []})
    db.build_database(tmp_path)
    with pytest.raises(ValueError, match="incomplete"):
        memory.publish()


def test_source_removal_requires_fresh_snapshot_before_publication(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    paired_catalog(tmp_path)
    memory.publish()
    original = memory.active()
    write(tmp_path / "config/sources.json", {})
    with pytest.raises(ValueError, match="rebuild before publication"):
        memory.publish()
    assert memory.active() == original


def test_partial_r2_delete_errors_leave_retry_marker(tmp_path, monkeypatch):
    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    paired_catalog(tmp_path)
    memory.publish()
    remove_demo(tmp_path)
    delete = memory.s3.delete_objects
    monkeypatch.setattr(
        memory.s3,
        "delete_objects",
        lambda **kwargs: {
            "Errors": [{"Key": kwargs["Delete"]["Objects"][0]["Key"], "Code": "AccessDenied"}]
        },
    )
    with pytest.raises(RuntimeError, match="could not delete"):
        memory.publish()
    assert memory.document(memory.active())["source_purge_pending"]
    monkeypatch.setattr(memory.s3, "delete_objects", delete)
    memory.publish()
    assert memory.document(memory.active())["source_purge_pending"] is False


def test_repeated_failure_refreshes_timestamp_and_deduplicates_api_alias(tmp_path):
    from datetime import UTC, datetime

    record_issue(tmp_path, SOURCE, "Release check", "HTTP 502")
    checked = datetime.now(UTC).isoformat()
    record_issue(tmp_path, "https://api.github.com/repos/owner/demo", "Release check", "HTTP 502")
    rows = read_issues(tmp_path)
    assert len(rows) == 1
    assert rows[0]["source"] == SOURCE and rows[0]["observed_at"] >= checked


def test_invalid_inventory_cannot_purge_caches(tmp_path):
    paired_catalog(tmp_path)
    path = tmp_path / "internal/cache/history/archive.json"
    previous = path.read_bytes()
    write(tmp_path / "config/sources.json", {"typo": {}})
    with pytest.raises(ValueError, match="requires a repository"):
        clean_inputs(tmp_path)
    assert path.read_bytes() == previous


def test_orphaned_source_cache_is_not_saved_in_future_checkpoint(tmp_path):
    paired_catalog(tmp_path)
    orphan = tmp_path / "internal/cache/bundles/removed-patch-bundles"
    write(orphan / "removed-stable-patches-list.json", {"patches": [{"name": "Old patch"}]})
    clean_inputs(tmp_path)
    assert not orphan.exists()


def test_removed_entities_are_absent_from_public_id_and_availability_indexes(tmp_path):
    paired_catalog(tmp_path)
    manifest = remove_demo(tmp_path)
    folder = tmp_path / "database" / manifest["snapshot"]
    public_ids = db.read_json(folder / "ids.json")
    assert not any("com.only" in key for key in public_ids["package"])
    assert db.read_json(folder / "availability.json")["retired_history"] == []
    private_ids = db.read_json(tmp_path / "database/ids.json")
    assert any("com.only" in key for key in private_ids["package"])


def test_disabling_source_preserves_cached_exclusive_app_metadata(tmp_path):
    paired_catalog(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")
    for key, row in inventory.items():
        if key.startswith("demo-"):
            row["disabled"] = True
    write(tmp_path / "config/sources.json", inventory)
    db.build_database(tmp_path)
    assert (
        db.read_json(tmp_path / "database/app-metadata.json")["apps"]["com.only"]["app_name"]
        == "Exclusive"
    )


def test_refresh_keeps_disabled_packages_private_until_reenabled_or_removed(tmp_path):
    from scripts.refresh_app_metadata import refresh

    paired_catalog(tmp_path)
    path = tmp_path / "config/sources.json"
    inventory = db.read_json(path)
    for key, row in inventory.items():
        if key.startswith("demo-"):
            row["disabled"] = True
    write(path, inventory)
    snapshot = tmp_path / "database" / db.build_database(tmp_path)["snapshot"]
    assert "com.only" not in {r["name"] for r in db.read_json(snapshot / "packages.json")}
    assert "com.only" not in {r["package_name"] for r in db.read_json(snapshot / "apps.json")}
    # Compact restores include the bundle summaries, not the full package index.
    (snapshot / "package-records.json").unlink()
    cached = refresh(tmp_path, None, budget=0)
    assert cached["apps"]["com.only"]["app_name"] == "Exclusive"
    for row in inventory.values():
        row.pop("disabled", None)
    write(path, inventory)
    snapshot = tmp_path / "database" / db.build_database(tmp_path)["snapshot"]
    apps = {app["package_name"]: app for app in db.read_json(snapshot / "apps.json")}
    assert apps["com.only"]["app_name"] == "Exclusive"
    remove_demo(tmp_path)
    assert "com.only" not in db.read_json(tmp_path / "database/app-metadata.json")["apps"]


def test_replaced_inventory_does_not_retain_exclusive_provider_labels(tmp_path):
    paired_catalog(tmp_path)
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    for patches in folder.glob("*-patches-list.json"):
        proof = folder / patches.name.replace("-patches-list", "-extraction")
        write(proof, {
            **db.read_json(proof), "status": "runtime_timeout", "file_hash": "b" * 64,
            "patch_list_hash": None,
        })
        patches.unlink()
    db.build_database(tmp_path, restore=False)
    assert set(db.read_json(tmp_path / "database/app-metadata.json")["apps"]) == {"com.video"}


@pytest.mark.parametrize("mode", ["updated", "removed", "provider", "partial", "purge"])
def test_recovered_inventory_uses_current_app_labels_in_d1_and_snapshot(
    tmp_path, monkeypatch, mode
):
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    memory = MemoryCloud(tmp_path)
    apps_path = tmp_path / "config/apps.json"
    write(apps_path, {"com.only": {
        "app_name": "Old manual name", "icon_url": "https://cdn.example.test/old.png",
    }})
    paired_catalog(tmp_path)
    memory.publish()
    folder = tmp_path / "internal/cache/bundles/demo-patch-bundles"
    for patches in folder.glob("*-patches-list.json"):
        proof = folder / patches.name.replace("-patches-list", "-extraction")
        write(proof, {**db.read_json(proof), "status": "runtime_timeout", "patch_list_hash": None})
        patches.unlink()
    # One app is still indexed by the second source. The other exists only in recovery.
    overrides = {
        name: {"app_name": "Updated " + name, "icon_url": f"https://cdn.example.test/{name}.png"}
        for name in ("com.video", "com.only")
    }
    expected = dict(overrides)
    source = "manual"
    if mode != "updated":
        del overrides["com.only"]
        expected["com.only"] = {"app_name": "com.only", "icon_url": None}
        source = None
    provider = {"app_name": "From provider", "icon_url": "https://cdn.example.test/new.png"}
    if mode == "purge":
        inventory = tmp_path / "config/sources.json"
        sources = db.read_json(inventory)
        del sources["empty-dev"]
        write(inventory, sources)
    if mode in {"provider", "partial", "purge"}:
        expected["com.only"] = dict(provider)
        source = "fdroid"
    if mode == "partial":
        overrides["com.only"] = {"app_name": "Current name"}
        expected["com.only"].update(overrides["com.only"])
        source = "manual"
    write(apps_path, overrides)
    metadata = tmp_path / "database/app-metadata.json"
    if mode == "removed":
        metadata.unlink(missing_ok=True)
    elif mode in {"provider", "partial", "purge"}:
        write(metadata, {"apps": {"com.only": {**provider, "metadata_source": "fdroid"}}})
    # The refresh job updates the provider cache before building the local snapshot.
    db.build_database(tmp_path, restore=False)
    memory.publish()
    active = memory.active()
    document = memory.document(active)
    memory.verify_database(active["seq"], document)
    records = {(r["kind"], r["key"]): r["data"] for r in memory.read_records(document)}
    files = cloud.document_files(document)

    def read(name):
        return json.loads(memory.verified_blob(files[name]))

    def check(row):
        values = expected[row.get("package_name") or row["name"]]
        assert {key: row[key] for key in values} == values
        if row.get("package_name") == "com.only":
            assert row["metadata_source"] == source

    for (kind, _), row in records.items():
        if kind in ("app", "package"):
            check(row)
    for name in ("apps.json", "package-records.json"):
        for row in read(name):
            check(row)
    patches = [p for name in files if name.startswith("patches/") for p in read(name)]
    assert len(patches) == 2
    for patch in patches:
        stored = records["patch", patch["id"]]
        assert stored["compatiblePackages"] == stored["packages"] == patch["packages"]
        for row in patch["packages"]:
            check(row)
    if mode == "purge":
        assert db.read_json(metadata)["apps"]["com.only"]["app_name"] == provider["app_name"]
    if mode == "provider":
        memory.download_catalog(document, refresh_inputs=True)
        db.build_database(tmp_path, restore=False)
        assert db.read_json(metadata)["apps"]["com.only"]["app_name"] == provider["app_name"]


def test_failed_parser_still_collects_bundle_issues(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from scripts import run_catalog_refresh as refresh

    folder = fixture(tmp_path)
    wrapper = tmp_path / "bundle-parser/gradlew"
    wrapper.parent.mkdir()
    wrapper.write_text("")
    monkeypatch.setattr(refresh, "restore_catalog_cache", lambda root: None)
    monkeypatch.setattr(refresh.subprocess, "run", lambda *args, **kwargs: None)
    state = refresh.Refresh(tmp_path, cloudflare=True)

    def phase(kind, command, **kwargs):
        if kind == "PATCHES":
            write(
                folder / "demo-stable-extraction.json",
                {
                    "attempted_at": datetime.now(UTC).isoformat(),
                    "version": "v1",
                    "status": "download_failure",
                },
            )
            raise RuntimeError("Parser stopped")

    monkeypatch.setattr(state, "phase", phase)
    with pytest.raises(RuntimeError, match="Parser stopped"):
        state._run()
    assert any(row["phase"] == "Patch extraction" for row in read_issues(tmp_path))


def test_removed_unpublished_source_also_cleans_orphaned_r2_data(tmp_path, monkeypatch):
    import hashlib

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    temporary = "https://github.com/owner/unpublished"
    archive_path = tmp_path / "internal/cache/history/archive.json"
    saved = db.read_json(archive_path)
    saved["sources"][temporary] = {"source_url": temporary, "status": "incomplete"}
    write(archive_path, saved)
    orphan_key = "objects/" + hashlib.sha256(b"unpublished source data").hexdigest()
    memory.put(orphan_key, b"unpublished source data")
    db.build_database(tmp_path)
    assert (tmp_path / "internal/cache/source-removals.json").exists()
    memory.publish()
    assert orphan_key not in memory.objects
    assert not (tmp_path / "internal/cache/source-removals.json").exists()


def test_legacy_generation_remains_verifiable(tmp_path, monkeypatch):
    import hashlib

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    document = memory.document(memory.active())
    document.pop("identity_digest")
    document.pop("refresh_inputs")
    records_hash = hashlib.sha256(cloud.encode(document["record_blocks"])).hexdigest()
    generation = hashlib.sha256(
        cloud.encode([document["base_generation"], records_hash])
    ).hexdigest()[:24]
    document["manifest"].update(generation=generation, snapshot="snapshots/" + generation)
    memory.verify_document(document)


@pytest.mark.parametrize("interrupt", [False, True])
def test_noop_source_purge_clears_abandoned_version_boundaries(tmp_path, monkeypatch, interrupt):
    from test_cloudflare_catalog import archive

    memory = MemoryCloud(tmp_path)
    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    catalog(tmp_path)
    memory.publish()
    original = memory.active()
    row = next(
        row
        for row in memory.read_records(memory.document(original))
        if row["kind"] == "source"
    )
    abandoned = original["seq"] + 1
    memory.sql(
        "INSERT INTO catalog_generations(seq,generation,manifest_key,status)"
        " VALUES(?,?,?,'staging')",
        [abandoned, "f" * 24, "generations/" + "f" * 24 + ".json"],
    )
    changed = {**row["data"], "name": "Unpublished change"}
    memory.insert_rows(
        [
            (
                row["kind"],
                row["key"],
                abandoned,
                cloud.encode(changed).decode(),
                cloud.record_hash(changed),
            )
        ]
    )
    # Removing an unpublished source requests cleanup without changing the catalog.
    write(
        tmp_path / "internal/cache/source-removals.json",
        ["https://github.com/owner/unpublished"],
    )
    if interrupt:
        original_sql = memory.sql

        def interrupted_sql(statement, params=()):
            if statement.startswith("DELETE FROM catalog_records WHERE NOT"):
                raise RuntimeError("Interrupted source purge")
            return original_sql(statement, params)

        monkeypatch.setattr(memory, "sql", interrupted_sql)
        with pytest.raises(RuntimeError, match="Interrupted source purge"):
            memory.publish()
        monkeypatch.setattr(memory, "sql", original_sql)
    else:
        memory.publish()
        assert memory.sql("SELECT seq FROM catalog_generations") == [{"seq": original["seq"]}]
        assert all(row["to_seq"] is None for row in memory.sql("SELECT * FROM catalog_records"))
    assert memory.active() == original
    # A subsequent update must not lose unchanged rows when the discarded seq is reused.
    archive(tmp_path, [release(1, body="Next refresh notes")])
    memory.publish()
    memory.verify_database(memory.active()["seq"], memory.document(memory.active()))
