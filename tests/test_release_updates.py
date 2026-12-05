"""Release updates retain identity while refreshing provider state."""

import importlib.util
import shutil
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from test_generate_database import db, fixture, snapshot, write

from scripts.release_assets import digest_matches, release_assets
from scripts.release_history import save_history
from scripts.source_policy import (
    PERMANENT_STATUS,
    save_availability,
    source_availability,
    write_extraction_policy,
)


def metadata_module():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "release_update_metadata",
        Path(__file__).resolve().parents[1] / "scripts/refresh_source_metadata.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("expanded", [False, True])
def test_saved_history_preserves_repository_name_ending_in_dev(tmp_path, expanded):
    from scripts.source_policy import source_channels

    fixture(tmp_path)
    url = "https://github.com/owner/example-dev"
    inventory = {"example-dev": {"patches": url, "disabled": False}}
    write(tmp_path / "config/sources.json", inventory)
    inputs = source_channels(inventory, tmp_path) if expanded else inventory
    release = {"tag_name": "v1", "assets": [{"url": "https://example.test/bundle.rvp"}]}
    registry = save_history(tmp_path, inputs, {url: [release]})
    assert [row["alias"] for row in registry.values()] == ["example-dev"]
    directory, _ = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    source, = db.read_json(directory / "sources.json")
    assert source["aliases"] == ["example-dev"]


@pytest.mark.parametrize(("field", "value"), [
    ("version", ["invalid"]), ("download_url", ["invalid"]), ("bundle_type", ["invalid"]),
    ("provider_digest", {"value": "broken"}),
    ("version", ""), ("version", "N/A"), ("download_url", "N/A"),
    ("version", "  "), ("version", " n/a "), ("download_url", "  "), ("download_url", "n/a"),
    ("download_url", "https://example.test/patches-sources.jar"),
])
def test_malformed_channel_cannot_displace_latest_historical_release(tmp_path, field, value):
    from scripts.release_history import mark_latest_history

    folder = fixture(tmp_path)
    url = "https://github.com/owner/demo"
    inventory = {"demo-stable": {"patches": url}}
    archived = tmp_path / "internal/cache/history/archive-patch-bundles"
    path = archived / "archive-stable-patches-bundle.json"
    raw = {"version": "v1", "download_url": url + "/v1.rvp", "created_at": "2025-01-01"}
    write(path, raw)
    registry = {"archive-stable": {
        "patches": url, "cache_path": path.relative_to(tmp_path).as_posix(),
    }}
    write(folder / "demo-stable-patches-bundle.json", {
        **raw, "version": "v2", "created_at": "2026-01-01", field: value,
    })

    mark_latest_history(tmp_path, registry, inventory, observations={})
    assert registry["archive-stable"]["is_latest"]


@pytest.mark.parametrize(("cached_flag", "prerelease"), [(None, True), ("false", False)])
def test_latest_channel_uses_history_category_when_cached_flag_is_invalid(
    tmp_path, cached_flag, prerelease
):
    from scripts.release_history import mark_latest_history

    source = "https://github.com/owner/demo"
    inventory = {"demo-latest": {"patches": source, "latest": True}}
    cache = tmp_path / "internal/cache"
    registry = {}
    for alias, date, flag in (("older", "2025-01-01", not prerelease),
                              ("current", "2025-02-01", prerelease)):
        raw = {"version": alias, "download_url": f"{source}/{alias}.rvp", "created_at": date}
        path = cache / f"history/{alias}-patch-bundles/{alias}-stable-patches-bundle.json"
        write(path, raw)
        registry[alias + "-stable"] = {
            "patches": source, "cache_path": path.relative_to(tmp_path).as_posix(),
            "prerelease": flag,
        }
        if alias == "current":
            write(cache / "bundles/demo-patch-bundles/demo-latest-patches-bundle.json",
                  {**raw, "is_prerelease": cached_flag})

    mark_latest_history(tmp_path, registry, inventory, observations={})
    assert {key for key, row in registry.items() if row["is_latest"]} == {"older-stable"}


@pytest.mark.parametrize("canonical_present", [True, False])
def test_history_ranking_and_catalog_agree_on_channel_filename_precedence(
    tmp_path, canonical_present
):
    from scripts.release_history import mark_latest_history

    folder = fixture(tmp_path)
    (folder / "demo-latest-patches-bundle.json").unlink()
    canonical = folder / "demo-stable-patches-bundle.json"
    raw = db.read_json(canonical)
    source = "https://github.com/owner/demo"
    versions = {"v1": "2025-01-01", "v2": "2025-02-01", "v3": "2025-03-01"}
    for name, version in [
        ("demo-stable.json", "v3"), ("demo-stable-patches.json", "v2"),
        (canonical.name, "v1"),
    ]:
        write(folder / name, {**raw, "version": version, "created_at": versions[version]})
    if not canonical_present:
        canonical.unlink()
    archive = tmp_path / "internal/cache/history/old-patch-bundles/old-stable-patches-bundle.json"
    write(archive, {**raw, "version": "history", "created_at": "2025-02-15"})
    rows = {"old-stable": {
        "patches": source, "cache_path": archive.relative_to(tmp_path).as_posix(),
    }}

    mark_latest_history(tmp_path, rows, db.read_json(tmp_path / "config/sources.json"))
    assert rows["old-stable"]["is_latest"] is canonical_present
    write(archive.parent.parent / "sources.json", rows)
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert [b["version"] for b in bundles if "stable" in b["channels"]] == [
        "v1" if canonical_present else "v3"
    ]


@pytest.mark.parametrize("channel_has_proof", [True, False])
@pytest.mark.parametrize("history_date", ["2026-03-01", None])
def test_latest_release_uses_updated_history_date_for_matching_channel(
    tmp_path, channel_has_proof, history_date
):
    folder = fixture(tmp_path, verified=channel_has_proof)
    source = "https://github.com/owner/demo"
    current = db.read_json(folder / "demo-stable-patches-bundle.json")
    other_date = "2026-02-01" if history_date else "2025-12-01"
    releases = [
        {"tag_name": "v1", "created_at": history_date,
         "assets": [{"url": current["download_url"]}]},
        {"tag_name": "v2", "created_at": other_date, "assets": [{"url": source + "/v2.rvp"}]},
    ]
    inventory = db.read_json(tmp_path / "config/sources.json")
    rows = save_history(tmp_path, inventory, {source: releases})
    assert not any(row["is_latest"] for row in rows.values())  # The v1 channel covers the latest.

    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    latest, = (bundle for bundle in bundles if bundle["is_latest"])
    assert latest["version"] == "v1"
    assert latest["created_at"] == (history_date or current["created_at"])


def test_history_only_release_uses_updated_date_with_snapshot_proof(tmp_path):
    folder = fixture(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")
    source = "https://github.com/owner/demo"
    old_asset = {"url": "https://example.test/demo.rvp", "digest": "sha256:" + "a" * 64}
    archived = {"tag_name": "v1", "created_at": "2026-01-01", "assets": [old_asset]}
    save_history(tmp_path, inventory, {source: [archived]})
    _, first = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert first[0]["metadata_status"] == "verified"

    new_asset = {"url": "https://example.test/new.rvp"}
    current = {"tag_name": "v2", "created_at": "2026-02-01", "assets": [new_asset]}
    for path in folder.glob("*-patches-bundle.json"):
        write(path, {"version": "v2", "download_url": new_asset["url"]})
    archived["created_at"] = "2026-03-01"
    save_history(tmp_path, inventory, {source: [current, archived]})

    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    old = next(row for row in rows if row["version"] == "v1")
    assert old["channels"] == []
    assert old["metadata_status"] == "verified"
    assert old["created_at"] == archived["created_at"]
    assert old["is_latest"]


@pytest.mark.parametrize("first_refresh", ["new", "published", "unpublished"])
def test_latest_history_survives_reordering_equally_dated_releases(tmp_path, first_refresh):
    from scripts.release_history import history_identity

    fixture(tmp_path)
    source = "https://github.com/owner/tied"
    inventory = {"tied": {"patches": source, "disabled": False}}
    write(tmp_path / "config/sources.json", inventory)

    def release(version):
        return {
            "tag_name": version, "created_at": "2025-10-01T00:00:00Z",
            "assets": [{"url": f"{source}/{version}.rvp"}],
        }

    versions = sorted(["v1", "v2"], key=lambda version: history_identity(
        source, version, f"{source}/{version}.rvp"
    ))
    batches = [versions[::-1], versions]
    if first_refresh != "new":
        batches = [[versions[-1]], versions, versions[::-1]]
    winner = None
    for batch in batches:
        registry = save_history(tmp_path, inventory, {source: [release(v) for v in batch]})
        latest, = (row for row in registry.values() if row["is_latest"])
        queued = db.read_json(tmp_path / latest["cache_path"])["version"]
        if winner is None:
            winner = queued
        assert queued == winner
        if first_refresh == "unpublished" and len(batch) == 1:
            continue  # Discovery completed before its catalog snapshot was published.
        _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
        assert [row["version"] for row in bundles if row["is_latest"]] == [winner]


def test_replacement_preserves_public_and_numeric_ids(tmp_path):
    folder = fixture(tmp_path)
    _, original = snapshot(tmp_path, db.build_database(tmp_path))
    original = original[0]
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-patches-bundle.json"
        raw = db.read_json(path)
        raw["download_url"] = "https://example.test/replacement.rvp"
        write(path, raw)
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert len(rows) == 1
    assert (rows[0]["id"], rows[0]["legacy_id"]) == (original["id"], original["legacy_id"])
    assert rows[0]["download_url"].endswith("/replacement.rvp")
    assert rows[0]["need_patches_update"]
    assert rows[0]["metadata_status"] != "verified"


def test_provider_digest_invalidates_historical_proof_and_survives_restore(tmp_path):
    root = tmp_path / "original"
    fixture(root)
    inventory = db.read_json(root / "config/sources.json")
    release = {
        "tag_name": "v0",
        "created_at": "2025-01-01T00:00:00Z",
        "assets": [
            {
                "browser_download_url": "https://example.test/history.rvp",
                "digest": "sha256:" + "a" * 64,
            }
        ],
    }
    registry = save_history(root, inventory, {"https://github.com/owner/demo": [release]})
    key, settings = next(iter(registry.items()))
    folder = (root / settings["cache_path"]).parent
    patches = folder / f"{key}-patches-list.json"
    write(
        patches,
        {
            "version": "v0",
            "patches": [{"name": "Old patch"}],
            "metadata_schema_version": db.PATCH_METADATA_SCHEMA_VERSION,
        },
    )
    write(
        folder / f"{key}-extraction.json",
        {
            "version": "v0",
            "download_url": release["assets"][0]["browser_download_url"],
            "status": "verified",
            "file_hash": "a" * 64,
            "patch_list_hash": db.digest(patches.read_bytes()),
        },
    )
    _, rows = snapshot(root, db.build_database(root, restore=False))
    old = next(row for row in rows if row["version"] == "v0")
    assert old["metadata_status"] == "verified"
    release["assets"][0]["digest"] = "sha256:" + "b" * 64
    save_history(root, inventory, {"https://github.com/owner/demo": [release]})
    _, rows = snapshot(root, db.build_database(root, restore=False))
    changed = next(row for row in rows if row["version"] == "v0")
    assert changed["id"] == old["id"]
    assert changed["need_patches_update"]
    assert changed["metadata_status"] != "verified"
    fresh = tmp_path / "fresh"
    for directory in ("config", "database"):
        shutil.copytree(root / directory, fresh / directory)
    _, restored = snapshot(fresh, db.build_database(fresh))
    row = next(row for row in restored if row["version"] == "v0")
    assert row["provider_digest"] == "sha256:" + "b" * 64
    assert row["need_patches_update"]
    assert row["id"] == old["id"]


def test_provider_digests_are_retained_and_compared():
    asset = release_assets(
        {"assets": [{"url": "https://example.test/a.rvp", "digest": "SHA256:" + "A" * 64}]}
    )[0]
    assert digest_matches(asset["provider_digest"], "a" * 64)
    assert not digest_matches(asset["provider_digest"], "b" * 64)
    assert not digest_matches("opaque-new", "a" * 64, "opaque-old")
    assert digest_matches("opaque-new", "a" * 64, "opaque-new")


@pytest.mark.parametrize("code", [404, 410, 451])
def test_permanent_repository_errors_publish_reason_without_disabling(tmp_path, code):
    fixture(tmp_path)
    module = metadata_module()
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(code))
    ) as client:
        module.refresh(tmp_path, client)
    assert source_availability(tmp_path)["https://github.com/owner/demo"] == PERMANENT_STATUS[code]
    folders = write_extraction_policy(tmp_path)
    assert "demo-patch-bundles" in folders
    path, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    source = next(row for row in db.read_json(path / "sources.json") if row["repo"] == "demo")
    assert source["enabled"]
    assert source["unavailable_reason"] == PERMANENT_STATUS[code]
    assert rows


def test_availability_clears_only_after_metadata_and_release_recovery(tmp_path):
    fixture(tmp_path)
    url = "https://github.com/owner/demo"
    save_availability(tmp_path, {url: PERMANENT_STATUS[404]})
    module = metadata_module()
    now = datetime(2026, 10, 9, tzinfo=UTC)
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    ) as client:
        module.refresh(tmp_path, client, now=now)
    assert source_availability(tmp_path)[url] == PERMANENT_STATUS[404]
    write(tmp_path / "internal/cache/release-checks.json", {url: True})
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(503))) as client:
        module.refresh(tmp_path, client, now=now)
    assert source_availability(tmp_path)[url] == PERMANENT_STATUS[404]
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    ) as client:
        module.refresh(tmp_path, client, now=now)
    assert url not in source_availability(tmp_path)
    assert "demo-patch-bundles" not in write_extraction_policy(tmp_path)


def test_job_history_retains_older_phase_ids_across_fresh_runners(tmp_path):
    fixture(tmp_path)
    jobs = [
        {
            "job_id": str(uuid.uuid5(uuid.NAMESPACE_URL, str(i))),
            "job_type": "PATCHES",
            "status": "COMPLETED",
            "started_at": "2026-01-01T00:00:00Z",
            "completed_at": "2026-01-01T00:01:00Z",
            "error": None,
        }
        for i in range(130)
    ]
    write(tmp_path / "internal/cache/refresh-jobs.json", jobs)
    path, _ = snapshot(tmp_path, db.build_database(tmp_path))
    published = db.read_json(path / "refresh-jobs.json")
    assert len(published) == 130
    oldest = next(row for row in published if row["job_id"] == jobs[0]["job_id"])
    write(tmp_path / "internal/cache/refresh-jobs.json", [])
    path, _ = snapshot(tmp_path, db.build_database(tmp_path))
    assert (
        next(
            row
            for row in db.read_json(path / "refresh-jobs.json")
            if row["job_id"] == oldest["job_id"]
        )
        == oldest
    )


def test_restored_channel_status_does_not_clear_an_unavailable_reason(tmp_path):
    fixture(tmp_path)
    url = "https://github.com/owner/demo"
    save_availability(tmp_path, {url: PERMANENT_STATUS[404]})
    write(tmp_path / "internal/cache/bundles/discovery-status.json", {"demo-latest": "available"})
    module = metadata_module()
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    ) as client:
        module.refresh(tmp_path, client)
    assert source_availability(tmp_path)[url] == PERMANENT_STATUS[404]


def test_failed_new_binary_does_not_inherit_old_historical_proof(tmp_path):
    folder = fixture(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")
    release = {
        "tag_name": "v1",
        "created_at": "2026-01-01T00:00:00Z",
        "assets": [{"browser_download_url": "https://example.test/demo.rvp"}],
    }
    registry = save_history(tmp_path, inventory, {"https://github.com/owner/demo": [release]})
    key, item = next(iter(registry.items()))
    historical = (tmp_path / item["cache_path"]).parent
    patches = historical / f"{key}-patches-list.json"
    write(patches, {"version": "v1", "patches": [{"name": "Old binary patch"}]})
    write(
        historical / f"{key}-extraction.json",
        {
            "version": "v1",
            "download_url": release["assets"][0]["browser_download_url"],
            "status": "verified",
            "file_hash": "a" * 64,
            "attempted_at": "2026-01-01T00:00:00Z",
            "patch_list_hash": db.digest(patches.read_bytes()),
        },
    )
    _, original = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(path)
        status.update(
            status="runtime_parsing_failure",
            file_hash="b" * 64,
            attempted_at="2026-01-02T00:00:00Z",
            patch_list_hash=None,
        )
        write(path, status)
    for _ in range(2):
        _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
        assert len(rows) == 1
        assert rows[0]["id"] == original[0]["id"]
        assert rows[0]["file_hash"] == "b" * 64
        assert rows[0]["need_patches_update"]
        assert rows[0]["metadata_status"] != "verified"


def test_newer_historical_extraction_supersedes_a_channel_binary_observation(tmp_path):
    folder = fixture(tmp_path)
    registry = save_history(
        tmp_path,
        db.read_json(tmp_path / "config/sources.json"),
        {
            "https://github.com/owner/demo": [
                {
                    "tag_name": "v1",
                    "created_at": "2026-01-01T00:00:00Z",
                    "assets": [{"browser_download_url": "https://example.test/demo.rvp"}],
                }
            ],
        },
    )
    key, item = next(iter(registry.items()))
    historical = (tmp_path / item["cache_path"]).parent
    patches = historical / f"{key}-patches-list.json"
    write(
        patches,
        {
            "version": "v1",
            "patches": [{"name": "New binary patch"}],
            "metadata_schema_version": db.PATCH_METADATA_SCHEMA_VERSION,
        },
    )
    write(
        historical / f"{key}-extraction.json",
        {
            "version": "v1",
            "download_url": "https://example.test/demo.rvp",
            "status": "verified",
            "file_hash": "b" * 64,
            "attempted_at": "2026-01-02T00:00:00Z",
            "patch_list_hash": db.digest(patches.read_bytes()),
        },
    )
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(path)
        status["attempted_at"] = "2026-01-01T00:00:00Z"
        write(path, status)
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert rows[0]["file_hash"] == "b" * 64
    assert rows[0]["metadata_status"] == "verified"


@pytest.mark.parametrize("keep_history_input", [True, False])
def test_newer_published_binary_survives_channel_cache_loss(tmp_path, keep_history_input):
    folder = fixture(tmp_path)
    for path in folder.glob("*-extraction.json"):
        write(path, {**db.read_json(path), "attempted_at": "2026-01-01T12:00:00Z"})
    db.build_database(tmp_path)
    db.restore_catalog_cache(tmp_path)
    history = tmp_path / "internal/cache/history"
    historical_proof = next(history.rglob("*-extraction.json"))
    old_proof = historical_proof.read_bytes()
    for path in folder.glob("*-extraction.json"):
        write(path, {
            **db.read_json(path),
            "file_hash": "b" * 64,
            "attempted_at": "2026-01-01T15:00:00+02:00",
        })
    _, published = snapshot(tmp_path, db.build_database(tmp_path))
    assert published[0]["file_hash"] == "b" * 64
    shutil.rmtree(folder)
    if not keep_history_input:
        next(history.rglob("*-patches-bundle.json")).unlink()
    db.restore_catalog_cache(tmp_path)
    for channel in ("latest", "stable"):
        assert db.read_json(folder / f"demo-{channel}-extraction.json")["file_hash"] == "b" * 64
    assert historical_proof.read_bytes() == old_proof
    _, rebuilt = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert rebuilt[0]["file_hash"] == published[0]["file_hash"]
    assert rebuilt[0]["channels"] == ["latest", "stable"]


@pytest.mark.parametrize(("old_family", "new_name", "keep"), [
    ("Morphe:V1", "patches.rvp", False),
    ("ReVanced:V4", "patches.rvp", True),
    (None, "patches.rvp", True),
    (None, "patches.mpp", False),
    ({"invalid": "family"}, "patches.rvp", False),
])
def test_discovery_reconciles_formats_at_extensionless_url(tmp_path, old_family, new_name, keep):
    folder = fixture(tmp_path)
    current = folder / "demo-stable-patches-bundle.json"
    url = "https://example.test/download/42"
    raw = {**db.read_json(current), "download_url": url}
    if old_family:
        raw["bundle_type"] = old_family
    write(current, raw)
    proof = folder / "demo-stable-extraction.json"
    retained = proof.read_bytes()
    source = "https://github.com/owner/demo"
    save_history(tmp_path, db.read_json(tmp_path / "config/sources.json"), {
        source: [{"tag_name": "v1", "assets": [{"name": new_name, "browser_download_url": url}]}]
    })
    assert current.exists() == keep
    assert proof.read_bytes() == retained


def test_modern_jar_pointer_is_retired_when_discovery_selects_legacy_runtime(tmp_path):
    folder = fixture(tmp_path)
    current = folder / "demo-stable-patches-bundle.json"
    url = "https://example.test/patches.jar"
    write(current, {**db.read_json(current), "download_url": url})
    proof = folder / "demo-stable-extraction.json"
    retained = proof.read_bytes()
    source = "https://github.com/owner/demo"
    rows = save_history(tmp_path, db.read_json(tmp_path / "config/sources.json"), {
        source: [{"tag_name": "v1", "assets": [{"browser_download_url": url}]}],
    })
    row, = rows.values()
    assert row["is_latest"]
    assert not current.exists()
    assert proof.read_bytes() == retained


@pytest.mark.parametrize(("suffix", "family"), [("%2Empp", "Morphe:V1"), (".re%73eam", "Reseam")])
def test_catalog_infers_runtime_from_decoded_url_path(tmp_path, suffix, family):
    folder = fixture(tmp_path)
    for raw in folder.glob("*-patches-bundle.json"):
        write(raw, {"version": "v1", "download_url": f"https://example.test/patches{suffix}?v=1"})
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["bundle_type"] == family


def test_catalog_keeps_legacy_runtime_for_nested_patch_url(tmp_path):
    folder = fixture(tmp_path)
    for raw in folder.glob("*-patches-bundle.json"):
        write(raw, {"patches": {"version": "v1", "url": "https://example.test/patches.mpp"}})
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    bundle, = bundles
    assert bundle["bundle_type"] == "ReVanced:v21"


def test_current_cache_restore_preserves_binary_observation_time(tmp_path):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-extraction.json"
        value = db.read_json(path)
        value["attempted_at"] = "2026-01-02T00:00:00Z"
        write(path, value)
    db.build_database(tmp_path, restore=False)
    # Keep the history cache while restoring a missing current-channel cache.
    shutil.rmtree(folder)
    db.restore_catalog_cache(tmp_path)
    status = db.read_json(folder / "demo-latest-extraction.json")
    assert status["attempted_at"] == "2026-01-02T00:00:00Z"


@pytest.mark.parametrize("has_integration", [False, True])
@pytest.mark.parametrize("shared_identity", [False, True])
def test_historical_extraction_keeps_current_legacy_integration_metadata(
    tmp_path, has_integration, shared_identity
):
    original = fixture(tmp_path, verified=False)
    # Visit history before current channels to exercise identity coalescing.
    inventory = db.read_json(tmp_path / "config/sources.json")
    write(
        tmp_path / "config/sources.json",
        {key.replace("demo-", "zzdemo-"): value for key, value in inventory.items()},
    )
    folder = original.with_name("zzdemo-patch-bundles")
    original.rename(folder)
    integrations = (
        {"version": "v1", "url": "https://example.test/integrations.apk"}
        if has_integration
        else None
    )
    for channel in ("latest", "stable"):
        write(
            folder / f"zzdemo-{channel}-patches-bundle.json",
            {
                "patches": {"version": "v1", "url": "https://example.test/patches.jar"},
                "integrations": integrations,
                "bundle_type": "ReVanced:v21",
            },
        )
    registry = save_history(
        tmp_path,
        db.read_json(tmp_path / "config/sources.json"),
        {
            "https://github.com/owner/demo": [
                {
                    "tag_name": "v1",
                    "created_at": "2026-01-01T00:00:00Z",
                    "assets": [{"browser_download_url": "https://example.test/patches.jar"}],
                }
            ],
        },
    )
    key, item = next(iter(registry.items()))
    historical = (tmp_path / item["cache_path"]).parent
    # An older channel configuration must not bring back removed integrations.
    raw = db.read_json(tmp_path / item["cache_path"])
    raw["integrations"] = {"version": "v0", "url": "https://example.test/old.apk"}
    write(tmp_path / item["cache_path"], raw)
    patches = historical / f"{key}-patches-list.json"
    write(
        patches,
        {
            "version": "v1",
            "metadata_schema_version": db.PATCH_METADATA_SCHEMA_VERSION,
            "patches": [{"name": "Legacy patch"}],
        },
    )
    write(
        historical / f"{key}-extraction.json",
        {
            "version": "v1",
            "download_url": "https://example.test/patches.jar",
            "status": "verified",
            "file_hash": "a" * 64,
            "patch_list_hash": db.digest(patches.read_bytes()),
        },
    )
    if shared_identity:
        for channel in ("latest", "stable"):
            current_patches = folder / f"zzdemo-{channel}-patches-list.json"
            shutil.copyfile(patches, current_patches)
            shutil.copyfile(
                historical / f"{key}-extraction.json",
                folder / f"zzdemo-{channel}-extraction.json",
            )
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert rows[0]["metadata_status"] == "verified"
    assert rows[0]["integrations"] == integrations


@pytest.mark.parametrize("digest", [None, "sha256:" + "a" * 64])
@pytest.mark.parametrize("legacy", [False, True])
def test_generated_provider_digest_is_accepted_by_bundle_schema(tmp_path, digest, legacy):
    from scripts.validate_json import BUNDLE_VALIDATOR

    fixture(tmp_path)
    registry = save_history(
        tmp_path,
        db.read_json(tmp_path / "config/sources.json"),
        {
            "https://github.com/owner/demo": [
                {
                    "tag_name": "v0",
                    "created_at": "2025-01-01T00:00:00Z",
                    "assets": [
                        {
                            "browser_download_url": "https://example.test/history."
                            + ("jar" if legacy else "rvp"),
                            "digest": digest,
                        }
                    ],
                }
            ],
        },
    )
    raw = db.read_json(tmp_path / next(iter(registry.values()))["cache_path"])
    assert raw["provider_digest"] == digest
    assert not list(BUNDLE_VALIDATOR.iter_errors(raw))
