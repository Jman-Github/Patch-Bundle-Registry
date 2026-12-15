import gzip
import hashlib
import json
import os

import pytest

from scripts import historical_cache, history_files
from scripts.generate_database import parser_revision
from scripts.history_files import read_index, write_index
from scripts.release_history import restore_observations, save_history
from scripts.source_cleanup import clean_inputs

NESTED_JSON = b"[" * 12_000
SOURCE = "https://github.com/example/patches"
INVENTORY = {"source": {"url": SOURCE, "aliases": ["example"]}}
HISTORY = {
    "bundle": {
        "source_id": "source", "version": "v1", "download_url": SOURCE + "/v1.rvp",
        "bundle_type": "ReVanced:v22", "is_prerelease": False, "is_latest": True,
        "extraction_status": "verified", "metadata_status": "verified",
        "file_hash": "a" * 64, "patcher_runtime": "test:1",
        "patch_metadata_version": "v1", "patch_metadata_schema_version": 3,
    },
    "patches": [{"name": "One patch"}],
}


def restore(root):
    historical_cache.restore_history(root, {"id": HISTORY}, INVENTORY)


@pytest.mark.parametrize(("helpers", "positions", "expected"), [
    ([], [1, 0], ["Second", "First"]),
    (["Helper"], [2, 0], ["Second", "Helper", "First"]),
    (["Helper"], None, ["First", "Second", "Helper"]),
])
def test_restored_list_keeps_snapshot_patch_positions(tmp_path, helpers, positions, expected):
    item = {
        **HISTORY,
        "patches": [{"name": "First"}, {"name": "Second"}],
        "internal_patches": [{"name": name, "hidden": True} for name in helpers],
    }
    if positions is not None:
        item["patch_positions"] = positions
    historical_cache.restore_history(tmp_path, {"id": item}, INVENTORY)
    path, = (tmp_path / "internal/cache/history").rglob("*-patches-list.json")
    assert [patch["name"] for patch in json.loads(path.read_bytes())["patches"]] == expected


@pytest.mark.parametrize("after", ["patches-bundle", "patches-list", "extraction"])
def test_interrupted_restore_finishes_offline(tmp_path, monkeypatch, after):
    write = historical_cache.atomic_write

    def interrupt(path, data):
        write(path, data)
        if path.name.endswith(after + ".json"):
            raise InterruptedError

    with monkeypatch.context() as scoped:
        scoped.setattr(historical_cache, "atomic_write", interrupt)
        with pytest.raises(InterruptedError):
            restore(tmp_path)
    restore(tmp_path)
    registry = read_index(tmp_path / "internal/cache/history/sources.json")
    key, row = next(iter(registry.items()))
    directory = (tmp_path / row["cache_path"]).parent
    record = json.loads((directory / f"{key}-extraction.json").read_bytes())
    patches = (directory / f"{key}-patches-list.json").read_bytes()
    assert record["status"] == "verified"
    assert record["patch_list_hash"] == hashlib.sha256(patches).hexdigest()
    assert json.loads(patches)["patches"] == HISTORY["patches"]


@pytest.mark.parametrize("interrupted_write", ["releases.json.gz", "releases.json"])
def test_interrupted_discovery_keeps_new_history_when_the_host_goes_offline(
    tmp_path, monkeypatch, interrupted_write
):
    inventory = {"example": {"patches": SOURCE}}
    config = tmp_path / "config/sources.json"
    config.parent.mkdir()
    config.write_text(json.dumps(inventory), encoding="utf-8")

    def release(version):
        return {
            "tag_name": version,
            "assets": [{"browser_download_url": f"{SOURCE}/{version}.rvp"}],
        }

    previous = save_history(tmp_path, inventory, {SOURCE: [release("v1")]})
    old_raw = tmp_path / next(iter(previous.values()))["cache_path"]
    write = history_files.atomic_write

    def interrupt(path, data):
        write(path, data)
        if path.name == interrupted_write:
            raise InterruptedError

    with monkeypatch.context() as scoped:
        scoped.setattr(history_files, "atomic_write", interrupt)
        with pytest.raises(InterruptedError):
            save_history(tmp_path, inventory, {SOURCE: [release("v2")]})

    clean_inputs(tmp_path)
    recovered = save_history(tmp_path, inventory, {})
    new_raw = tmp_path / next(iter(recovered.values()))["cache_path"]
    assert read_index(new_raw.parent.parent / "releases.json") == {SOURCE: {"v2": False}}
    assert json.loads(new_raw.read_bytes())["version"] == "v2"
    assert not old_raw.exists()


@pytest.mark.parametrize("entry", ["catalog", "discovery"])
@pytest.mark.parametrize("local", [{}, {SOURCE: {}}], ids=["unobserved", "confirmed-empty"])
def test_recovery_uses_later_snapshot_only_without_local_observations(tmp_path, entry, local):
    restore(tmp_path)
    configure_cleanup(tmp_path)
    path = tmp_path / "internal/cache/history/releases.json"
    write_index(path, local)
    snapshot = next((tmp_path / "database/snapshots").iterdir())
    available = {SOURCE: {"v1": False}}
    (snapshot / "releases.json").write_text(json.dumps(available))
    if entry == "catalog":
        restore_observations(path, snapshot)
    else:
        save_history(tmp_path, {"example": {"patches": SOURCE}}, {})
    assert read_index(path) == (local or available)


@pytest.mark.parametrize("matching_proof", [True, False])
@pytest.mark.parametrize("damage", ["truncated", "utf16"])
def test_registered_history_repairs_damaged_input_from_surviving_proof(
    tmp_path, matching_proof, damage
):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    raw = next(directory.rglob("*-patches-bundle.json"))
    original = raw.read_bytes()
    proof = next(directory.rglob("*-extraction.json"))
    if not matching_proof:
        record = json.loads(proof.read_bytes())
        record["download_url"] = SOURCE + "/replacement.rvp"
        proof.write_text(json.dumps(record))
    damaged = b"{" if damage == "truncated" else original.decode().encode("utf-16")
    raw.write_bytes(damaged)
    restore(tmp_path)
    assert raw.read_bytes() == (original if matching_proof else damaged)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("missing_version", [False, True])
@pytest.mark.parametrize("conflict", [None, "surviving_field", "proof", "missing_proof"])
def test_registered_partial_input_recovers_only_with_matching_evidence(
    tmp_path, legacy, missing_version, conflict
):
    bundle = dict(HISTORY["bundle"])
    if legacy:
        bundle.update(bundle_type="ReVanced:v21", download_url=SOURCE + "/v1.jar")
    history = {"id": {**HISTORY, "bundle": bundle}}
    historical_cache.restore_history(tmp_path, history, INVENTORY)
    directory = tmp_path / "internal/cache/history"
    raw = next(directory.rglob("*-patches-bundle.json"))
    proof = next(directory.rglob("*-extraction.json"))
    expected = {**json.loads(raw.read_bytes()), "description": "Edited after the snapshot"}
    partial = dict(expected)
    if legacy:
        partial["patches"] = dict(expected["patches"])
    identity = partial["patches"] if legacy else partial
    url_key = "url" if legacy else "download_url"
    del identity["version" if missing_version else url_key]
    if conflict == "surviving_field":
        if missing_version:
            identity[url_key] = SOURCE + "/replacement"
        else:
            identity["version"] = "v2"
    elif conflict == "proof":
        record = {**json.loads(proof.read_bytes()), "file_hash": "b" * 64}
        proof.write_text(json.dumps(record))
    elif conflict == "missing_proof":
        proof.unlink()
    damaged = json.dumps(partial).encode()
    raw.write_bytes(damaged)
    saved_proof = proof.read_bytes() if proof.exists() else None

    historical_cache.restore_history(tmp_path, history, INVENTORY)

    if conflict:
        assert raw.read_bytes() == damaged
    else:
        assert json.loads(raw.read_bytes()) == expected
    assert (proof.read_bytes() if proof.exists() else None) == saved_proof


def test_restore_respects_runtime_inferred_from_surviving_input(tmp_path):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    raw = next(directory.rglob("*-patches-bundle.json"))
    bundle = HISTORY["bundle"]
    patches_input = {"version": bundle["version"], "url": bundle["download_url"]}
    raw.write_text(json.dumps({"patches": patches_input}))
    proof = next(directory.rglob("*-extraction.json"))
    proof.unlink()
    patches = next(directory.rglob("*-patches-list.json"))
    patches.unlink()

    restore(tmp_path)
    assert not proof.exists()
    assert not patches.exists()


def test_restore_retains_nonempty_patch_list_without_a_version(tmp_path):
    bundle = {**HISTORY["bundle"], "metadata_status": "stale", "extraction_status": "unverified",
              "patch_metadata_version": None, "patch_list_available": True}
    history = {"id": {**HISTORY, "bundle": bundle}}
    historical_cache.restore_history(tmp_path, history, INVENTORY)
    folder = tmp_path / "internal/cache/history"
    path = next(folder.rglob("*-patches-list.json"))
    from scripts.validate_json import PATCH_LIST_VALIDATOR

    restored = json.loads(path.read_bytes())
    assert restored["patches"] == HISTORY["patches"]
    assert restored["version"] is None
    PATCH_LIST_VALIDATOR.validate(restored)
    assert not PATCH_LIST_VALIDATOR.is_valid({**restored, "patches": []})
    record = json.loads(next(folder.rglob("*-extraction.json")).read_bytes())
    assert record["patch_list_hash"] is None


def test_restore_skips_inventory_with_empty_string_version(tmp_path):
    bundle = {**HISTORY["bundle"], "patch_metadata_version": "", "metadata_status": "stale",
              "extraction_status": "unverified", "patch_list_available": True}
    historical_cache.restore_history(tmp_path, {"id": {**HISTORY, "bundle": bundle}}, INVENTORY)
    folder = tmp_path / "internal/cache/history"
    assert list(folder.rglob("*-patches-bundle.json"))
    assert not list(folder.rglob("*-patches-list.json"))


def test_restore_preserves_newer_local_evidence(tmp_path):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    path = next(directory.rglob("*-patches-list.json"))
    proof = next(directory.rglob("*-extraction.json"))
    current = json.loads(path.read_bytes())
    current["patches"] = [{"name": "Replacement"}]
    path.write_text(json.dumps(current))
    proof.unlink()
    restore(tmp_path)
    assert json.loads(path.read_bytes()) == current
    assert not proof.exists()
    path.unlink()
    raw = next(directory.rglob("*-patches-bundle.json"))
    changed = json.loads(raw.read_bytes())
    changed["provider_digest"] = "sha256:" + "b" * 64
    raw.write_text(json.dumps(changed))
    restore(tmp_path)
    assert not path.exists()
    assert not proof.exists()
    assert json.loads(raw.read_bytes()) == changed


@pytest.mark.parametrize("name", ["sources.json", "releases.json"])
@pytest.mark.parametrize("damage", [b"{", NESTED_JSON], ids=["truncated", "nested"])
def test_damaged_index_recovers_before_offline_discovery(tmp_path, name, damage):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    write_index(directory / "releases.json", {SOURCE: {"v1": False}})
    path = directory / name
    before = read_index(path)
    path.write_bytes(damage)
    save_history(tmp_path, {"example": {"patches": SOURCE}}, {})
    assert read_index(path) == before


def test_duplicate_source_in_observations_recovers_complete_inventory(tmp_path):
    path = tmp_path / "internal/cache/history/releases.json"
    tagged = {SOURCE: {"v1": False}}
    write_index(path, tagged)
    key = json.dumps(SOURCE)
    path.write_bytes(f'{{{key}: {{"v1": false}}, {key}: {{}}}}'.encode())
    assert read_index(path, repair_backup=True) == tagged
    assert json.loads(gzip.decompress(path.with_suffix(".json.gz").read_bytes())) == tagged


@pytest.mark.parametrize("name", ["sources.json", "releases.json"])
def test_unrecoverable_index_is_preserved(tmp_path, name):
    path = tmp_path / "internal/cache/history" / name
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{")
    with pytest.raises(ValueError, match="Cannot recover"):
        save_history(tmp_path, {"example": {"patches": SOURCE}}, {})
    assert path.read_bytes() == b"{"


def test_revision_includes_compatibility_sources_and_normalizes_newlines(tmp_path):
    sources = tmp_path / "bundle-parser/src/main"
    shim = sources / "kotlin/app/revanced/patcher/Shim.kt"
    java = sources / "java/compat/Reference.java"
    for path in (shim, java):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"original\r\n")
    first = parser_revision(tmp_path)
    shim.write_bytes(b"original\n")
    assert parser_revision(tmp_path) == first
    shim.write_bytes(b"changed")
    second = parser_revision(tmp_path)
    assert second != first
    before = java.stat()
    java.write_bytes(b"replaced\r\n")
    os.utime(java, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert parser_revision(tmp_path) != second


@pytest.mark.parametrize("missing", ["patches-bundle", "patches-list", "extraction", "registry"])
def test_restore_repairs_single_missing_component(tmp_path, missing):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    if missing == "registry":
        # A pre-backup install can still have all three artifact files.
        (directory / "sources.json.gz").unlink()
        path = directory / "sources.json"
    else:
        path = next(directory.rglob(f"*-{missing}.json"))
    expected = path.read_bytes()
    path.unlink()
    restore(tmp_path)
    assert path.read_bytes() == expected


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
@pytest.mark.parametrize("from_backup", [False, True])
def test_recovered_registry_is_readable_by_utf8_consumers(tmp_path, encoding, from_backup):
    restore(tmp_path)
    registry = tmp_path / "internal/cache/history/sources.json"
    backup = registry.with_suffix(".json.gz")
    expected = read_index(registry)
    next(iter(expected.values()))["alias"] = "updated"
    data = json.dumps(expected).encode(encoding)
    if from_backup:
        registry.write_bytes(b"{")
        backup.write_bytes(gzip.compress(data))
    else:
        registry.write_bytes(data)

    assert read_index(registry, repair_backup=True) == expected
    assert json.loads(registry.read_text(encoding="utf-8")) == expected
    assert gzip.decompress(backup.read_bytes()) == registry.read_bytes()


@pytest.mark.parametrize("nested", [False, True], ids=["truncated", "nested"])
def test_damaged_backup_cannot_replace_damaged_registry(tmp_path, nested):
    restore(tmp_path)
    registry = tmp_path / "internal/cache/history/sources.json"
    registry.write_bytes(b"{")
    backup = registry.with_suffix(".json.gz")
    backup.write_bytes(gzip.compress(NESTED_JSON) if nested else backup.read_bytes()[:-4])
    with pytest.raises(ValueError, match="Cannot recover"):
        restore(tmp_path)
    assert registry.read_bytes() == b"{"


@pytest.mark.parametrize("registry_url", [SOURCE, "https://api.github.com/repos/example/patches"])
def test_restore_does_not_resurrect_a_replaced_asset(tmp_path, registry_url):
    replacement = {
        **HISTORY, "bundle": {**HISTORY["bundle"], "download_url": SOURCE + "/replacement.rvp"}
    }
    historical_cache.restore_history(tmp_path, {"new": replacement}, INVENTORY)
    registry = tmp_path / "internal/cache/history/sources.json"
    rows = read_index(registry)
    row, = rows.values()
    row["patches"] = registry_url
    write_index(registry, rows)
    before = registry.read_bytes()
    prior = {**HISTORY["bundle"], "channels": ["stable"]}
    selected = historical_cache.restore_history(
        tmp_path, {"old": {**HISTORY, "bundle": prior}}, INVENTORY
    )
    assert selected[(prior["source_id"], prior["version"], prior["download_url"])] is None
    assert registry.read_bytes() == before
    assert len(list(registry.parent.glob("*-patch-bundles"))) == 1


@pytest.mark.parametrize("missing", ["patches-list", "patches-bundle", "extraction"])
def test_restore_repairs_the_registered_legacy_folder(tmp_path, missing):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    registry = directory / "sources.json"
    rows = read_index(registry)
    key, = rows
    raw = tmp_path / rows[key]["cache_path"]
    legacy = directory / "example-patch-bundles"
    raw.parent.rename(legacy)
    for path in legacy.iterdir():
        path.rename(legacy / path.name.replace(key, "example-stable"))
    legacy_raw = legacy / "example-stable-patches-bundle.json"
    expected = {"example-stable": {
        **rows[key], "cache_path": legacy_raw.relative_to(tmp_path).as_posix(),
    }}
    write_index(registry, expected)
    target = legacy / f"example-stable-{missing}.json"
    original = target.read_bytes()
    target.unlink()

    restore(tmp_path)

    assert target.read_bytes() == original
    assert read_index(registry) == expected
    assert list(directory.glob("*-patch-bundles")) == [legacy]


@pytest.fixture
def shared_alias_cache(tmp_path):
    from test_generate_database import fixture, write

    current = fixture(tmp_path)
    alias = "demo-stable"
    repository = "https://github.com/owner/demo"
    write(tmp_path / "config/sources.json", {alias: {"patches": repository}})
    directory = tmp_path / "internal/cache/history"
    archived = directory / "legacy-patch-bundles"
    raw = archived / f"{alias}-patches-bundle.json"
    write(raw, {"version": "v0", "download_url": repository + "/old.rvp"})
    write(archived / f"{alias}-patches-list.json", {
        "version": "v0", "patches": [{"name": "Old", "compatiblePackages": {"com.old": ["1"]}}],
    })
    write_index(directory / "sources.json", {alias: {
        "patches": repository, "historical": True, "alias": "demo",
        "cache_path": raw.relative_to(tmp_path).as_posix(),
    }})
    return current, archived


def test_discovery_keeps_registered_legacy_extraction(tmp_path, shared_alias_cache):
    _, archived = shared_alias_cache
    source = "https://github.com/owner/demo"
    patches = archived / "demo-stable-patches-list.json"
    original = patches.read_bytes()
    releases = [{"tag_name": "v0", "assets": [{"browser_download_url": source + "/old.rvp"}]}]
    rows = save_history(tmp_path, {"demo": {"patches": source}}, {source: releases})
    clean_inputs(tmp_path)
    assert patches.read_bytes() == original
    assert (tmp_path / rows["demo-stable"]["cache_path"]).parent == archived


@pytest.mark.parametrize("published", [True, False])
def test_discovery_reconciles_a_damaged_legacy_input(tmp_path, shared_alias_cache, published):
    _, archived = shared_alias_cache
    source = "https://github.com/owner/demo"
    download = source + "/old.rvp"
    (archived / "demo-stable-patches-bundle.json").write_bytes(b"{")
    releases = [{"tag_name": "v0", "assets": [{"browser_download_url": download}]}]
    rows = save_history(
        tmp_path, {"demo": {"patches": source}}, {source: releases if published else []}
    )
    assert "demo-stable" not in rows
    if published:
        row, = rows.values()
        assert json.loads((tmp_path / row["cache_path"]).read_bytes())["download_url"] == download
    else:
        assert rows == {}


@pytest.mark.parametrize("owner", ["repository", "snapshot", "archive", "unknown"])
def test_cleanup_recovers_legacy_alias_after_both_indexes_are_lost(
    tmp_path, shared_alias_cache, owner
):
    _, archived = shared_alias_cache
    index = archived.parent / "sources.json"
    index.unlink()
    index.with_suffix(".json.gz").unlink()
    patches = archived / "demo-stable-patches-list.json"
    original = patches.read_bytes()
    if owner != "repository":
        raw = archived / "demo-stable-patches-bundle.json"
        data = json.loads(raw.read_bytes())
        data["download_url"] = "https://cdn.example.test/asset.rvp"
        raw.write_text(json.dumps(data))
        if owner == "snapshot":
            from test_generate_database import write

            snapshot = "snapshots/" + "b" * 24
            source = "https://github.com/owner/demo"
            bundle = {**HISTORY["bundle"], **data, "patch_metadata_version": None}
            write(tmp_path / "database/manifest.json", {"snapshot": snapshot})
            write(tmp_path / "database" / snapshot / "history.json", {
                "id": {"bundle": bundle},
                "damaged": {"bundle": {**bundle, "download_url": ["invalid"]}},
            })
            write(tmp_path / "database" / snapshot / "sources.json", [
                {"id": bundle["source_id"], "url": source, "aliases": ["demo"]},
            ])
        elif owner == "archive":
            from scripts.release_archive import reconcile_archive

            source = "https://github.com/owner/demo"
            asset = {"browser_download_url": data["download_url"]}
            releases = [{"tag_name": "v0", "assets": [asset]}]
            reconcile_archive(tmp_path, {"demo": {"patches": source}}, {source: releases})
        else:
            with pytest.raises(ValueError, match="Cannot determine legacy history source"):
                clean_inputs(tmp_path)
            assert not index.exists()
            assert patches.read_bytes() == original
            return
    clean_inputs(tmp_path)
    assert patches.read_bytes() == original
    assert (tmp_path / read_index(index)["demo-stable"]["cache_path"]).parent == archived


def test_rebuild_keeps_legacy_variant_in_hash_named_folder(tmp_path, shared_alias_cache):
    _, archived = shared_alias_cache
    source = "https://github.com/owner/demo"
    inventory = {"source": {"url": source, "aliases": ["demo"]}}
    historical_cache.restore_history(tmp_path, {"current": HISTORY}, inventory)
    registry = archived.parent / "sources.json"
    rows = read_index(registry)
    canonical_key, = set(rows) - {"demo-stable"}
    canonical = (tmp_path / rows[canonical_key]["cache_path"]).parent
    for file in archived.iterdir():
        file.rename(canonical / file.name)
    archived.rmdir()
    registry.unlink()
    registry.with_suffix(".json.gz").unlink()
    clean_inputs(tmp_path)
    assert set(read_index(registry)) == set(rows)
    assert (canonical / "demo-stable-patches-list.json").is_file()


@pytest.mark.parametrize("has_marker", [True, False])
def test_catalog_keeps_channel_and_history_with_same_alias(
    tmp_path, shared_alias_cache, has_marker
):
    from test_generate_database import db, snapshot, write

    if not has_marker:
        _, archived = shared_alias_cache
        registry = archived.parent / "sources.json"
        rows = read_index(registry)
        del rows["demo-stable"]["historical"]
        write_index(registry, rows)
    write(tmp_path / "internal/cache/bundles/discovery-status.json", {"demo-stable": "available"})
    release_url = "https://github.com/owner/demo/releases/tag/v1"
    write(tmp_path / "internal/cache/bundle-run-metadata.json", {
        "bundles": {"demo-stable": {"patches": {"release_url": release_url}}},
    })
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    by_version = {row["version"]: row for row in bundles}
    assert by_version["v1"]["channels"] == ["stable"]
    assert by_version["v1"]["release_url"] == release_url
    assert by_version["v0"]["channels"] == []
    assert by_version["v0"]["release_url"] is None
    assert by_version["v0"]["release_status"] == "unverified"


def test_partial_history_keeps_working_channel_available(tmp_path, shared_alias_cache):
    import shutil

    from test_generate_database import db, snapshot, write

    current, archived = shared_alias_cache
    write(archived / "demo-stable-patches-bundle.json", {"version": "v0", "download_url": "N/A"})
    directory, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert [bundle["version"] for bundle in bundles] == ["v1"]
    assert db.read_json(directory / "availability.json")["missing"] == []

    shutil.rmtree(tmp_path / "internal/cache")
    db.restore_catalog_cache(tmp_path)
    assert db.read_json(current / "demo-stable-patches-bundle.json")["version"] == "v1"


def test_enrichment_keeps_channel_and_history_with_same_alias(tmp_path, shared_alias_cache):
    from scripts.refresh_app_metadata import fresh_packages

    assert set(fresh_packages(tmp_path)) == {"com.video", "com.old"}


def test_force_refresh_skips_unreadable_proof_and_marks_other_inputs(
    tmp_path, shared_alias_cache, monkeypatch
):
    from scripts.prepare_refresh import prepare_extraction
    from scripts.source_policy import write_extraction_policy

    current, archived = shared_alias_cache
    good = current / "demo-stable-extraction.json"
    damaged = archived / good.name
    damaged.write_bytes(NESTED_JSON)
    write_extraction_policy(tmp_path)
    monkeypatch.setenv("CATALOG_SOURCE", "demo-stable")
    monkeypatch.setenv("CATALOG_FORCE", "true")

    prepare_extraction(tmp_path)
    assert json.loads(good.read_bytes())["force_pending"] is True
    assert damaged.read_bytes() == NESTED_JSON


def test_force_refresh_marks_a_readable_deeply_nested_record(
    tmp_path, shared_alias_cache, monkeypatch
):
    from scripts.prepare_refresh import prepare_extraction
    from scripts.source_policy import write_extraction_policy

    current, _ = shared_alias_cache
    proof = current / "demo-stable-extraction.json"
    nested = b"[" * 1400 + b"]" * 1400
    payload = b'{"status":"verified","extra":' + nested + b"}"
    try:
        json.loads(payload)
    except RecursionError:
        pytest.skip("This JSON decoder rejects the record before serialization")
    proof.write_bytes(payload)
    write_extraction_policy(tmp_path)
    monkeypatch.setenv("CATALOG_SOURCE", "demo-stable")
    monkeypatch.setenv("CATALOG_FORCE", "true")

    prepare_extraction(tmp_path)
    updated = json.loads(proof.read_bytes())
    assert updated["force_pending"] is True
    assert json.dumps(updated["extra"]).encode() == nested


@pytest.mark.parametrize("scenario", [
    "timeout", "digest_mismatch", "legacy_retry", "migration", "tampered", "different_owner",
    "embedded", "bad_count", "unattributed", "unattributed_history",
    "publishing", "publishing_embedded", "before_rename", "edited_after_rename",
])
def test_private_list_ownership_survives_snapshot_without_promoting_proof(tmp_path, scenario):
    from test_generate_database import db, fixture, snapshot, write

    folder = fixture(tmp_path, metadata_schema_version=2 if scenario == "migration" else 3)
    owner = "a" * 64
    observed = None if scenario in {"timeout", "digest_mismatch", "tampered"} else owner
    for proof in folder.glob("*-extraction.json"):
        row = db.read_json(proof)
        row["bundle_type"] = "ReVanced:v22"
        if scenario != "migration":
            row.update(
                status="runtime_parsing_failure" if observed else "artifact_download_timeout",
                file_hash=observed, retained_audit_list_hash=row.pop("patch_list_hash"),
            )
            if scenario != "legacy_retry":
                row["retained_audit_file_hash"] = owner
        if scenario in {
            "publishing", "publishing_embedded", "before_rename", "edited_after_rename",
        }:
            checksum = row["retained_audit_list_hash"]
            row["pending_inventory"] = {
                "list_hash": "0" * 64 if scenario == "before_rename" else checksum,
                "fallback_patch_count": 1 if scenario == "publishing_embedded" else None,
                "completeness_version": 0,
            }
            if scenario != "before_rename":
                row["retained_audit_list_hash"] = "0" * 64
            if scenario == "edited_after_rename":
                row["pending_inventory"]["list_hash"] = "1" * 64
        if scenario in {"unattributed", "unattributed_history", "tampered"}:
            row.update(runtime=None, retained_audit_unattributed=True)
        if scenario in {"embedded", "bad_count"}:
            row["fallback_patch_count"] = 1 if scenario == "embedded" else 2
        if scenario == "digest_mismatch":
            row["status"] = "artifact_digest_mismatch"
        if scenario == "tampered":
            row["retained_audit_list_hash"] = "0" * 64
        if scenario == "different_owner":
            row["retained_audit_file_hash"] = "b" * 64
        write(proof, row)
    folder, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundle["metadata_status"] == "unverified"
    assert bundle["file_hash"] == observed
    assert all(b"retained_audit" not in file.read_bytes() for file in folder.rglob("*.json")
               if file.name != "history.json")
    (tmp_path / "internal").rename(tmp_path / "previous-runner")
    history_only = scenario in {"timeout", "embedded", "unattributed_history"}
    if history_only:
        db.build_database(tmp_path, restore=False)
    db.restore_catalog_cache(tmp_path)
    proofs = list((tmp_path / "internal/cache").glob("*/*/*-extraction.json"))
    assert len(proofs) == (1 if history_only else 3)
    for proof in proofs:
        restored = db.read_json(proof)
        assert restored["file_hash"] == observed
        assert restored["patch_list_hash"] is None
        assert restored.get("retained_audit_unattributed", False) is scenario.startswith(
            "unattributed"
        )
        if scenario in {"tampered", "different_owner", "edited_after_rename"}:
            assert not restored.get("retained_audit_file_hash")
            assert not restored.get("retained_audit_list_hash")
        else:
            patches = proof.with_name(proof.name.replace("-extraction", "-patches-list"))
            assert restored["retained_audit_file_hash"] == owner
            assert restored["retained_audit_list_hash"] == db.digest(patches.read_bytes())
            assert restored["status"] == row["status"]
            embedded = scenario in {"embedded", "publishing_embedded"}
            assert restored.get("fallback_patch_count") == (1 if embedded else None)


@pytest.mark.parametrize("verified", [False, True])
def test_late_cooldown_survives_clean_runner_until_next_extraction(tmp_path, verified):
    from test_generate_database import db, fixture, snapshot, write

    current = fixture(tmp_path)
    history = tmp_path / "internal/cache/history"
    folder = history / "old-patch-bundles"
    raw = folder / "old-stable-patches-bundle.json"
    url = "https://example.test/old.rvp"
    write(raw, {"version": "v0", "download_url": url})
    write_index(history / "sources.json", {"old-stable": {
        "patches": "https://github.com/owner/demo", "historical": True, "alias": "demo",
        "cache_path": raw.relative_to(tmp_path).as_posix(),
    }})
    observed = "2025-01-01T00:00:00Z" if verified else None
    if verified:
        patches = folder / "old-stable-patches-list.json"
        write(patches, {**db.read_json(current / "demo-stable-patches-list.json"), "version": "v0"})
        write(folder / "old-stable-extraction.json", {
            **db.read_json(current / "demo-stable-extraction.json"), "version": "v0",
            "download_url": url, "attempted_at": observed,
            "patch_list_hash": db.digest(patches.read_bytes()),
            "force_pending": True, "completeness_version": 5, "bundle_type": "ReVanced:v22",
        })
    deferred = "2026-01-02T03:04:05.123456789Z"
    write(folder / "old-stable-history-deferred.json", deferred)
    stale = folder / "removed-stable-history-deferred.json"
    write(stale, deferred)
    base, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    old = next(row for row in rows if row["version"] == "v0")
    assert old["patch_refresh_attempted_at"] == observed
    assert all(b"history_deferred_at" not in file.read_bytes() for file in base.rglob("*.json")
               if file.name != "history.json")
    assert db.read_json(base / "history.json")[old["id"]]["history_deferred_at"] == deferred
    assert not stale.exists()

    (tmp_path / "internal").rename(tmp_path / "first-runner")
    db.build_database(tmp_path, restore=False)
    db.restore_catalog_cache(tmp_path)
    marker, = history.glob("*/*-history-deferred.json")
    assert db.read_json(marker) == deferred
    proof = marker.with_name(marker.name.replace("-history-deferred", "-extraction"))
    status = db.read_json(proof)
    assert status["attempted_at"] == observed
    assert (status.get("force_pending") is True) == verified
    assert status["file_hash"] == ("a" * 64 if verified else None)
    assert not list((tmp_path / "internal/cache/bundles").rglob("*-history-deferred.json"))

    marker.unlink()
    status.pop("force_pending", None)
    write(proof, {**status, "attempted_at": "2026-01-03T00:00:00Z"})
    db.build_database(tmp_path)
    (tmp_path / "internal").rename(tmp_path / "second-runner")
    db.restore_catalog_cache(tmp_path)
    assert not list(history.glob("*/*-history-deferred.json"))


@pytest.mark.parametrize("outcome", ["complete", "replace"])
def test_deferred_force_survives_clean_runner_until_processed(tmp_path, monkeypatch, outcome):
    from test_generate_database import db, fixture, snapshot, write

    from scripts.prepare_refresh import prepare_extraction
    from scripts.source_policy import write_extraction_policy

    current = fixture(tmp_path)
    source = "https://github.com/owner/demo"
    directory = tmp_path / "internal/cache/history"
    registry = {}
    for version in ("v0", "v1"):
        key = f"archive-{version}-stable"
        folder = directory / f"archive-{version}-patch-bundles"
        raw = folder / f"{key}-patches-bundle.json"
        url = f"https://example.test/{version}.rvp" if version == "v0" else "https://example.test/demo.rvp"
        write(raw, {"version": version, "download_url": url})
        registry[key] = {
            "patches": source, "historical": True, "alias": "demo",
            "cache_path": raw.relative_to(tmp_path).as_posix(),
        }
        patches = folder / f"{key}-patches-list.json"
        write(patches, {
            **db.read_json(current / "demo-stable-patches-list.json"), "version": version,
        })
        proof = folder / f"{key}-extraction.json"
        write(proof, {
            **db.read_json(current / "demo-stable-extraction.json"),
            "version": version, "download_url": url, "bundle_type": "ReVanced:v22",
            "completeness_version": 5, "patch_list_hash": db.digest(patches.read_bytes()),
        })
    write_index(directory / "sources.json", registry)
    write_extraction_policy(tmp_path)
    monkeypatch.setenv("CATALOG_FORCE", "true")
    prepare_extraction(tmp_path)
    monkeypatch.delenv("CATALOG_FORCE")
    for proof in (tmp_path / "internal/cache").glob("*/*/*-extraction.json"):
        status = db.read_json(proof)
        assert status["force_pending"] is True
        if status["version"] == "v1":
            status.pop("force_pending")
            write(proof, status)
    folder, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert {row["version"] for row in rows} == {"v0", "v1"}
    assert all(row["metadata_status"] == "verified" for row in rows)
    assert all(b"force_pending" not in file.read_bytes() for file in folder.rglob("*.json")
               if file.name != "history.json")
    (tmp_path / "internal").rename(tmp_path / "prior-runner")
    if outcome == "complete":
        # A snapshot-only checkpoint must not acknowledge unprocessed work.
        db.build_database(tmp_path, restore=False)
    db.restore_catalog_cache(tmp_path)
    proofs = {db.read_json(p)["version"]: p for p in directory.glob("*/*-extraction.json")}
    assert not db.read_json(proofs["v1"]).get("force_pending")
    pending = db.read_json(proofs["v0"])
    assert pending.pop("force_pending", None) is True
    assert pending["status"] == "verified"
    if outcome == "replace":
        pending["file_hash"] = "b" * 64
    write(proofs["v0"], pending)
    db.restore_catalog_cache(tmp_path)
    assert db.read_json(proofs["v0"]) == pending
    db.build_database(tmp_path, restore=False)
    (tmp_path / "internal").rename(tmp_path / "second-runner")
    db.restore_catalog_cache(tmp_path)
    restored = [db.read_json(p) for p in directory.glob("*/*-extraction.json")]
    assert {row["version"]: row["file_hash"] for row in restored} == {
        "v0": pending["file_hash"], "v1": "a" * 64,
    }
    assert not any(row.get("force_pending") for row in restored)


def test_force_refresh_selects_both_folders_for_shared_alias(
    tmp_path, shared_alias_cache, monkeypatch
):
    from test_generate_database import db, snapshot

    from scripts.prepare_refresh import prepare_extraction
    from scripts.source_policy import write_extraction_policy

    current, archived = shared_alias_cache
    current_proof = current / "demo-stable-extraction.json"
    old_proof = archived / current_proof.name
    original = json.loads(current_proof.read_bytes())
    old_proof.write_bytes(current_proof.read_bytes())
    write_extraction_policy(tmp_path)
    monkeypatch.setenv("CATALOG_SOURCE", "demo-stable")
    monkeypatch.setenv("CATALOG_FORCE", "true")
    prepare_extraction(tmp_path)
    for proof in (current_proof, old_proof):
        assert json.loads(proof.read_bytes()) == {**original, "force_pending": True}
    _, bundles = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    current_bundle = next(row for row in bundles if row["version"] == "v1")
    assert current_bundle["metadata_status"] == "verified"
    assert current_bundle["patch_count"] == 1


@pytest.mark.parametrize(
    "target", ["example-dev", "https://api.github.com/repos/team/example-dev", ""]
)
def test_force_refresh_respects_repository_names_and_disabled_folders(
    tmp_path, monkeypatch, target
):
    from test_generate_database import write

    from scripts.prepare_refresh import prepare_extraction
    from scripts.source_policy import write_extraction_policy

    inventory = {
        key: {"patches": "https://github.com/team/" + key, "disabled": key == "paused"}
        for key in ("example-dev", "example", "paused")
    }
    write(tmp_path / "config/sources.json", inventory)
    cache = tmp_path / "internal/cache"
    proofs = {}
    for name in inventory:
        folder = cache / "bundles" / (name + "-patch-bundles")
        proofs[name] = folder / (name + "-stable-extraction.json")
        write(proofs[name], {"version": "v1", "status": "verified"})
    # A different repository owns the identically named folder in the history cache.
    archived = cache / "history/example-dev-patch-bundles"
    raw = archived / "legacy-stable-patches-bundle.json"
    old_proof = archived / "legacy-stable-extraction.json"
    write(old_proof, {"version": "v0", "status": "verified"})
    original = old_proof.read_bytes()
    write_index(cache / "history/sources.json", {"legacy-stable": {
        "patches": inventory["paused"]["patches"],
        "cache_path": raw.relative_to(tmp_path).as_posix(),
    }})
    write_extraction_policy(tmp_path)
    monkeypatch.setenv("CATALOG_SOURCE", target)
    monkeypatch.setenv("CATALOG_FORCE", "true")
    prepare_extraction(tmp_path)
    blocked = set(json.loads((cache / "disabled-extraction.json").read_bytes()))
    assert old_proof.read_bytes() == original
    assert "history/example-dev-patch-bundles" in blocked
    for name, path in proofs.items():
        eligible = name == "example-dev" or (not target and name == "example")
        assert (path.parent.name not in blocked) == eligible
        assert bool(json.loads(path.read_bytes()).get("force_pending")) == eligible


@pytest.mark.parametrize("targeted", [False, True])
def test_force_refresh_in_folder_shared_by_two_repositories(tmp_path, monkeypatch, targeted):
    from test_generate_database import write

    from scripts.prepare_refresh import prepare_extraction
    from scripts.source_policy import write_extraction_policy

    active, other = SOURCE, "https://github.com/example/other"
    write(tmp_path / "config/sources.json", {
        "demo-latest": {"patches": active, "latest": True},
        "demo-stable": {"patches": other, "disabled": not targeted},
    })
    cache = tmp_path / "internal/cache"
    rows = {}
    for alias, url in [("demo-latest", active), ("demo-stable", other)]:
        name = f"{alias}-patches-bundle.json"
        rows[alias] = {
            "patches": url,
            "cache_path": f"internal/cache/history/shared-patch-bundles/{name}",
        }
        for folder in ("history/shared-patch-bundles", "bundles/demo-patch-bundles"):
            write(cache / folder / f"{alias}-extraction.json", {"status": "verified"})
    write_index(cache / "history/sources.json", rows)
    write_extraction_policy(tmp_path)
    monkeypatch.setenv("CATALOG_SOURCE", active if targeted else "")
    monkeypatch.setenv("CATALOG_FORCE", "true")
    prepare_extraction(tmp_path)
    rules = set(json.loads((cache / "disabled-extraction.json").read_bytes()))
    for folder in ("history/shared-patch-bundles", "bundles/demo-patch-bundles"):
        assert f"{folder}/demo-stable-patches-bundle.json" in rules
        assert folder not in rules and folder.split("/")[-1] not in rules
        first = json.loads((cache / folder / "demo-latest-extraction.json").read_bytes())
        second = json.loads((cache / folder / "demo-stable-extraction.json").read_bytes())
        assert first.get("force_pending") is True
        assert "force_pending" not in second


def test_retiring_channel_keeps_only_history_files_for_shared_alias(tmp_path, shared_alias_cache):
    from test_generate_database import write

    current, archived = shared_alias_cache
    write(tmp_path / "config/sources.json", {
        "alternate-latest": {"patches": "https://github.com/owner/demo", "latest": True},
    })
    clean_inputs(tmp_path)
    assert not current.exists()
    assert (archived / "demo-stable-patches-bundle.json").is_file()


@pytest.mark.parametrize("damaged", [None, b"{", b"[]"])
def test_history_extraction_issue_survives_a_damaged_channel_record(
    tmp_path, shared_alias_cache, damaged
):
    from scripts.refresh_issues import extraction_issues, read_issues

    current, archived = shared_alias_cache
    registry = archived.parent / "sources.json"
    rows = read_index(registry)
    rows["demo-stable"]["patches"] = "https://api.github.com/repos/owner/demo"
    write_index(registry, rows)
    if damaged is not None:
        (current / "demo-stable-extraction.json").write_bytes(damaged)
    record = {
        "attempted_at": "2030-01-02T00:00:00Z", "status": "download_failure", "version": "v0",
        "runtime_attempts": [None, {"runtime": "test:1", "status": "unavailable"}],
    }
    (archived / "demo-stable-extraction.json").write_text(json.dumps(record))

    extraction_issues(tmp_path, "2030-01-01T00:00:00Z")

    issue, = read_issues(tmp_path)
    assert issue["source"] == "https://github.com/owner/demo"
    assert issue["error"] == "v0: download_failure (test:1: unavailable)"


@pytest.mark.parametrize(
    "backup_contents", [gzip.compress(b"{}"), b"bad backup"], ids=["stale", "damaged"]
)
def test_noop_write_repairs_backup_from_healthy_primary(tmp_path, backup_contents):
    path = tmp_path / "releases.json"
    current = {SOURCE: {"v1": False}}
    write_index(path, current)
    original = path.read_bytes()
    backup = path.with_suffix(".json.gz")
    backup.write_bytes(backup_contents)
    write_index(path, current)
    assert gzip.decompress(backup.read_bytes()) == original
    path.unlink()
    assert read_index(path) == current


def test_write_replaces_unreadable_backup_when_primary_is_healthy(tmp_path, monkeypatch):
    path = tmp_path / "releases.json"
    current = {SOURCE: {"v1": False}}
    write_index(path, current)
    backup = path.with_suffix(".json.gz")
    backup.write_bytes(b"unreadable")
    read = type(path).read_bytes

    def read_bytes(file):
        if file == backup:
            raise PermissionError
        return read(file)

    with monkeypatch.context() as context:
        context.setattr(type(path), "read_bytes", read_bytes)
        write_index(path, current)
    assert gzip.decompress(backup.read_bytes()) == path.read_bytes()


@pytest.mark.parametrize("encoding", ["kotlin", "legacy-kotlin", "catalog"])
@pytest.mark.parametrize("missing", [True, False])
def test_list_recovers_with_original_writer_checksum(tmp_path, encoding, missing):
    item = {**HISTORY, "patches": [{"name": "Café", "options": []}]}
    if encoding == "legacy-kotlin":
        item["bundle"] = {**item["bundle"], "patch_metadata_schema_version": 0}
    history = {"id": item}
    historical_cache.restore_history(tmp_path, history, INVENTORY)
    directory = tmp_path / "internal/cache/history"
    patch_file = next(directory.rglob("*-patches-list.json"))
    patch_list = json.loads(patch_file.read_bytes())
    if encoding != "catalog":
        if encoding == "legacy-kotlin":
            del patch_list["metadata_schema_version"]
        original = json.dumps(patch_list, indent=4, ensure_ascii=False).encode()
    else:
        encoded = json.dumps(patch_list, indent=2, ensure_ascii=False, sort_keys=True)
        original = (encoded + "\n").encode()
    proof_file = next(directory.rglob("*-extraction.json"))
    proof = json.loads(proof_file.read_bytes())
    proof["patch_list_hash"] = hashlib.sha256(original).hexdigest()
    proof_file.write_text(json.dumps(proof))
    original_proof = proof_file.read_bytes()
    if missing:
        patch_file.unlink()
    else:
        patch_file.write_bytes(json.dumps(patch_list).encode())
        assert patch_file.read_bytes() != original
    historical_cache.restore_history(tmp_path, history, INVENTORY)
    assert patch_file.read_bytes() == original
    assert proof_file.read_bytes() == original_proof


def test_missing_list_recovers_kotlin_numeric_option_bytes(tmp_path):
    # Checksum produced by the installed JVM parser for this patch, including its numeric text.
    checksum = "aab1544c6986c3b5b107c580c57172f719bb93e881cde68ad2d22dcd96b14744"
    patch = {
        "name": "Numbers: 1e-07",
        "options": [{
            "default": [1e-7, 0.001, -0.000125, 10000000.0, 1.23e20, -0.0, 5e-324],
            "title": "keep 10000000.0",
        }],
    }
    history = {"id": {**HISTORY, "patches": [patch]}}
    historical_cache.restore_history(tmp_path, history, INVENTORY)
    directory = tmp_path / "internal/cache/history"
    patch_file = next(directory.rglob("*-patches-list.json"))
    proof_file = next(directory.rglob("*-extraction.json"))
    proof = json.loads(proof_file.read_bytes())
    proof["patch_list_hash"] = checksum
    proof_file.write_text(json.dumps(proof))
    patch_file.unlink()

    historical_cache.restore_history(tmp_path, history, INVENTORY)

    data = patch_file.read_bytes()
    assert hashlib.sha256(data).hexdigest() == checksum
    assert json.loads(data)["patches"] == [patch]
    assert json.loads(proof_file.read_bytes()) == proof


def test_restore_uses_snapshot_entry_matching_local_artifact(tmp_path):
    current = {**HISTORY, "bundle": {**HISTORY["bundle"], "file_hash": "b" * 64},
               "patches": [{"name": "Updated patch"}]}
    historical_cache.restore_history(tmp_path, {"current": current}, INVENTORY)
    directory = tmp_path / "internal/cache/history"
    patch_file = next(directory.rglob("*-patches-list.json"))
    original = patch_file.read_bytes()
    patch_file.unlink()
    historical_cache.restore_history(tmp_path, {"old": HISTORY, "current": current}, INVENTORY)
    assert patch_file.read_bytes() == original


def test_missing_raw_does_not_revive_replaced_url(tmp_path):
    replacement = {
        **HISTORY, "bundle": {**HISTORY["bundle"], "download_url": SOURCE + "/replacement.rvp"}
    }
    historical_cache.restore_history(tmp_path, {"new": replacement}, INVENTORY)
    directory = tmp_path / "internal/cache/history"
    before = read_index(directory / "sources.json")
    next(directory.rglob("*-patches-bundle.json")).unlink()
    restore(tmp_path)
    assert read_index(directory / "sources.json") == before


def configure_cleanup(root, with_snapshot=True):
    (root / "config").mkdir()
    (root / "config/sources.json").write_text(json.dumps({"example": {"patches": SOURCE}}))
    if with_snapshot:
        snapshot = "snapshots/" + "1" * 24
        folder = root / "database" / snapshot
        folder.mkdir(parents=True)
        (root / "database/manifest.json").write_text(json.dumps({"snapshot": snapshot}))
        (folder / "history.json").write_text(json.dumps({"entry": HISTORY}))
        (folder / "sources.json").write_text(json.dumps([{"id": "source", **INVENTORY["source"]}]))


def test_cleanup_preserves_local_evidence_while_rebuilding_missing_registry(tmp_path):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    registry = directory / "sources.json"
    registry.unlink()
    registry.with_suffix(".json.gz").unlink()
    patch_file = next(directory.rglob("*-patches-list.json"))
    newer = json.loads(patch_file.read_bytes())
    newer["patches"] = [{"name": "More recent local extraction"}]
    patch_file.write_text(json.dumps(newer))
    configure_cleanup(tmp_path)
    clean_inputs(tmp_path)
    assert json.loads(patch_file.read_bytes()) == newer
    assert len(read_index(registry)) == 1


@pytest.mark.parametrize("with_snapshot", [True, False])
def test_cleanup_recovers_a_local_replacement_without_its_registry(tmp_path, with_snapshot):
    replacement = {
        **HISTORY, "bundle": {**HISTORY["bundle"], "download_url": SOURCE + "/replacement.rvp"}
    }
    historical_cache.restore_history(tmp_path, {"current": replacement}, INVENTORY)
    directory = tmp_path / "internal/cache/history"
    registry = directory / "sources.json"
    previous_keys = set(read_index(registry))
    raw = next(directory.rglob("*-patches-bundle.json"))
    original = raw.read_bytes()
    registry.unlink()
    registry.with_suffix(".json.gz").unlink()
    configure_cleanup(tmp_path, with_snapshot)
    clean_inputs(tmp_path)
    assert set(read_index(registry)) == previous_keys
    assert raw.read_bytes() == original


@pytest.mark.parametrize("flag", [[], "false"])
def test_registry_rebuild_classifies_damaged_channel_flags_from_the_tag(tmp_path, flag):
    version = "v2-beta.1"
    bundle = {**HISTORY["bundle"], "version": version, "patch_metadata_version": version}
    historical_cache.restore_history(tmp_path, {"id": {**HISTORY, "bundle": bundle}}, INVENTORY)
    configure_cleanup(tmp_path, with_snapshot=False)
    directory = tmp_path / "internal/cache/history"
    raw = next(directory.rglob("*-patches-bundle.json"))
    raw.write_text(json.dumps({**json.loads(raw.read_bytes()), "is_prerelease": flag}))
    registry = directory / "sources.json"
    registry.unlink()
    registry.with_suffix(".json.gz").unlink()

    clean_inputs(tmp_path)

    row, = read_index(registry).values()
    assert row["prerelease"] is True
    assert raw.is_file()


def test_single_index_write_survives_pending_discovery(tmp_path):
    from scripts.history_files import HISTORY_INDEX_UPDATE

    pending = {"sources.json": {}, "releases.json": {SOURCE: {"v1": False}}}
    (tmp_path / HISTORY_INDEX_UPDATE).write_text(json.dumps(pending))
    newer = {SOURCE: {"v2": True}}

    write_index(tmp_path / "releases.json", newer)

    assert read_index(tmp_path / "releases.json") == newer
    assert read_index(tmp_path / "sources.json") == {}


@pytest.mark.parametrize(("local_flag", "observations", "expected"), [
    (True, {SOURCE: {"v1": False}}, False),
    (["true"], {}, False),
    (True, {}, True),
])
def test_snapshot_restores_registry_channel(tmp_path, local_flag, observations, expected):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    registry = directory / "sources.json"
    registry.unlink()
    registry.with_suffix(".json.gz").unlink()
    raw = next(directory.rglob("*-patches-bundle.json"))
    raw.write_text(json.dumps({**json.loads(raw.read_bytes()), "is_prerelease": local_flag}))
    write_index(directory / "releases.json", observations)

    restore(tmp_path)

    row, = read_index(registry).values()
    assert row["prerelease"] is expected


def test_restore_keeps_legacy_replacement_for_a_prerelease_tag(tmp_path):
    version = "v2-beta.1"
    prior = {**HISTORY["bundle"], "version": version, "patch_metadata_version": version,
             "is_prerelease": True, "channels": ["dev"]}
    current = {**prior, "download_url": SOURCE + "/replacement.rvp"}
    historical_cache.restore_history(tmp_path, {"id": {**HISTORY, "bundle": current}}, INVENTORY)
    registry_path = tmp_path / "internal/cache/history/sources.json"
    registry = read_index(registry_path)
    row, = registry.values()
    del row["prerelease"]
    write_index(registry_path, registry)
    raw_path = tmp_path / row["cache_path"]
    raw = json.loads(raw_path.read_bytes())
    del raw["is_prerelease"]
    raw_path.write_text(json.dumps(raw), encoding="utf-8")

    selections = historical_cache.restore_history(
        tmp_path, {"id": {**HISTORY, "bundle": prior}}, INVENTORY
    )

    assert read_index(registry_path) == registry
    assert selections["source", version, prior["download_url"]] is None


def test_missing_list_with_different_proof_is_left_for_extraction(tmp_path):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    patch_file = next(directory.rglob("*-patches-list.json"))
    patch_file.unlink()
    proof_file = next(directory.rglob("*-extraction.json"))
    proof = json.loads(proof_file.read_bytes())
    proof["patch_list_hash"] = "f" * 64
    proof_file.write_text(json.dumps(proof))
    restore(tmp_path)
    assert not patch_file.exists()
    assert json.loads(proof_file.read_bytes()) == proof

@pytest.mark.parametrize("with_backup", [True, False])
def test_cleanup_rejects_registry_key_that_disagrees_with_cache_path(tmp_path, with_backup):
    restore(tmp_path)
    configure_cleanup(tmp_path)
    directory = tmp_path / "internal/cache/history"
    registry = directory / "sources.json"
    expected = read_index(registry)
    raw = next(directory.rglob("*-patches-bundle.json"))
    damaged = {"different-stable": next(iter(expected.values()))}
    registry.write_text(json.dumps(damaged))
    if with_backup:
        clean_inputs(tmp_path)
        assert read_index(registry) == expected
    else:
        registry.with_suffix(".json.gz").unlink()
        with pytest.raises(ValueError, match="Cannot recover"):
            clean_inputs(tmp_path)
        assert json.loads(registry.read_bytes()) == damaged
    assert raw.is_file()


@pytest.mark.parametrize(("live_observations", "interrupt"), [
    (True, False), (False, False), (False, True)
])
def test_snapshot_inventory_cannot_delete_newer_local_cache(
    tmp_path, live_observations, interrupt, monkeypatch
):
    newer = {
        **HISTORY,
        "bundle": {**HISTORY["bundle"], "version": "v2", "download_url": SOURCE + "/v2.rvp",
                   "patch_metadata_version": "v2"},
    }
    historical_cache.restore_history(tmp_path, {"new": newer}, INVENTORY)
    configure_cleanup(tmp_path)
    directory = tmp_path / "internal/cache/history"
    raw = next(directory.rglob("*-patches-bundle.json"))
    registry = directory / "sources.json"
    registry.unlink()
    registry.with_suffix(".json.gz").unlink()
    snapshot = next((tmp_path / "database/snapshots").iterdir())
    previous = {SOURCE: {"v1": False}}
    (snapshot / "releases.json").write_text(json.dumps(previous))
    if live_observations:
        write_index(directory / "releases.json", previous)
    if interrupt:
        def interrupt_after_observations(path, value):
            write_index(path, value)
            if path.name == "releases.json":
                raise InterruptedError

        with monkeypatch.context() as context:
            context.setattr(historical_cache, "write_index", interrupt_after_observations)
            with pytest.raises(InterruptedError):
                clean_inputs(tmp_path)
    clean_inputs(tmp_path)
    assert raw.exists() == (not live_observations)
    assert read_index(directory / "releases.json") == previous


def test_missing_raw_reuses_locally_verified_newer_extraction(tmp_path):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    raw = next(directory.rglob("*-patches-bundle.json"))
    original = raw.read_bytes()
    raw.unlink()
    patches = next(directory.rglob("*-patches-list.json"))
    updated = json.loads(patches.read_bytes())
    updated["patches"] = [{"name": "Recovered by a newer parser"}]
    metadata = json.dumps(updated).encode()
    patches.write_bytes(metadata)
    proof = next(directory.rglob("*-extraction.json"))
    local = json.loads(proof.read_bytes())
    local.update(patch_list_hash=hashlib.sha256(metadata).hexdigest(),
                 attempted_at="2026-11-25T09:00:00Z")
    record = json.dumps(local).encode()
    proof.write_bytes(record)
    restore(tmp_path)
    assert raw.read_bytes() == original
    assert patches.read_bytes() == metadata
    assert proof.read_bytes() == record


@pytest.mark.parametrize("changed", [{"bundle_type": "Morphe:V1"}, {"provider_digest": "new-etag"}])
def test_missing_raw_respects_local_extraction_identity(tmp_path, changed):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    raw = next(directory.rglob("*-patches-bundle.json"))
    raw.unlink()
    proof = next(directory.rglob("*-extraction.json"))
    record = {**json.loads(proof.read_bytes()), **changed}
    proof.write_text(json.dumps(record))
    restore(tmp_path)
    assert not raw.exists()
    assert json.loads(proof.read_bytes()) == record


@pytest.mark.parametrize("interrupt", [False, True])
def test_rebuilt_registry_ranks_restored_and_local_releases_together(
    tmp_path, interrupt, monkeypatch
):
    current = {
        **HISTORY,
        "bundle": {**HISTORY["bundle"], "created_at": "2026-01-01T00:00:00Z",
                   "version": "v2", "patch_metadata_version": "v2", "download_url": SOURCE + "/v2"},
    }
    historical_cache.restore_history(tmp_path, {"new": current}, INVENTORY)
    configure_cleanup(tmp_path)
    registry = tmp_path / "internal/cache/history/sources.json"
    new_key, = read_index(registry)
    registry.unlink()
    registry.with_suffix(".json.gz").unlink()
    if interrupt:
        def interrupt_before_observations(path, value):
            if path.name == "releases.json":
                raise InterruptedError
            write_index(path, value)

        with monkeypatch.context() as context:
            context.setattr(historical_cache, "write_index", interrupt_before_observations)
            with pytest.raises(InterruptedError):
                clean_inputs(tmp_path)
    clean_inputs(tmp_path)
    assert (registry.parent / "releases.json").is_file()
    restored = read_index(registry)
    assert len(restored) == 2
    assert [key for key, row in restored.items() if row["is_latest"]] == [new_key]

@pytest.mark.parametrize("entry_point", ["restore", "offline-discovery"])
def test_standalone_entry_points_preserve_newer_local_history(tmp_path, entry_point):
    newer = {
        **HISTORY, "bundle": {**HISTORY["bundle"], "version": "v2",
                              "patch_metadata_version": "v2", "download_url": SOURCE + "/v2"},
    }
    historical_cache.restore_history(tmp_path, {"new": newer}, INVENTORY)
    configure_cleanup(tmp_path)
    registry = tmp_path / "internal/cache/history/sources.json"
    new_key, = read_index(registry)
    registry.unlink()
    registry.with_suffix(".json.gz").unlink()
    if entry_point == "restore":
        from scripts.generate_database import restore_catalog_cache

        restore_catalog_cache(tmp_path)
    else:
        save_history(tmp_path, {"example": {"patches": SOURCE}}, {})
    assert new_key in read_index(registry)
    clean_inputs(tmp_path)
    assert (tmp_path / read_index(registry)[new_key]["cache_path"]).is_file()


@pytest.mark.parametrize("damaged", [
    b"{}", b"{", pytest.param(NESTED_JSON, id="nested"),
    b'{"version": "v99", "download_url": "https://example.test/wrong.rvp"}',
])
def test_rebuild_uses_existing_proof_when_bundle_input_is_damaged(tmp_path, damaged):
    restore(tmp_path)
    configure_cleanup(tmp_path)
    directory = tmp_path / "internal/cache/history"
    registry = directory / "sources.json"
    known = read_index(registry)
    raw = next(directory.rglob("*-patches-bundle.json"))
    original = raw.read_bytes()
    proof = next(directory.rglob("*-extraction.json"))
    record = proof.read_bytes()
    registry.unlink()
    registry.with_suffix(".json.gz").unlink()
    raw.write_bytes(damaged)
    clean_inputs(tmp_path)
    assert read_index(registry) == known
    assert raw.read_bytes() == original
    assert proof.read_bytes() == record


@pytest.mark.parametrize("missing", ["raw", "list"])
def test_restore_accepts_equivalent_sha256_provider_digests(tmp_path, missing):
    digest = HISTORY["bundle"]["file_hash"]
    item = {**HISTORY, "bundle": {**HISTORY["bundle"], "provider_digest": digest,
                                  "extracted_provider_digest": digest}}
    historical_cache.restore_history(tmp_path, {"id": item}, INVENTORY)
    directory = tmp_path / "internal/cache/history"
    raw = next(directory.rglob("*-patches-bundle.json"))
    patches = next(directory.rglob("*-patches-list.json"))
    proof = next(directory.rglob("*-extraction.json"))
    surviving = proof if missing == "raw" else raw
    saved = json.loads(surviving.read_bytes())
    saved["provider_digest"] = "SHA256:" + digest.upper()
    surviving.write_text(json.dumps(saved))
    path = raw if missing == "raw" else patches
    original = path.read_bytes()
    path.unlink()
    historical_cache.restore_history(tmp_path, {"id": item}, INVENTORY)
    assert path.read_bytes() == original
    assert json.loads(surviving.read_bytes()) == saved


@pytest.mark.parametrize("archive_available", [True, False])
def test_registry_rebuild_resolves_replaced_asset_only_with_archive_evidence(
    tmp_path, archive_available
):
    from scripts.release_archive import reconcile_archive

    configure_cleanup(tmp_path, with_snapshot=False)
    sources = {"example": {"patches": SOURCE}}
    for filename in ("old.rvp", "replacement.rvp"):
        releases = {SOURCE: [{"id": 1, "tag_name": "v1", "assets": [
            {"name": filename, "browser_download_url": SOURCE + "/" + filename}
        ]}]}
        reconcile_archive(tmp_path, sources, releases)
        newest = save_history(tmp_path, sources, releases)
    directory = tmp_path / "internal/cache/history"
    assert len(list(directory.glob("*-patch-bundles"))) == 2
    registry = directory / "sources.json"
    registry.unlink()
    registry.with_suffix(".json.gz").unlink()
    if not archive_available:
        (directory / "archive.json").unlink()
    clean_inputs(tmp_path)
    if archive_available:
        assert read_index(registry) == newest
        assert len(list(directory.glob("*-patch-bundles"))) == 1
    else:
        assert len(read_index(registry)) == 2
        assert len(list(directory.glob("*-patch-bundles"))) == 2


@pytest.mark.parametrize("damaged", [b"{", b"[]", pytest.param(NESTED_JSON, id="nested")])
def test_incomplete_extraction_record_does_not_block_another_release(tmp_path, damaged):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    proof = next(directory.rglob("*-extraction.json"))
    patches = next(directory.rglob("*-patches-list.json"))
    patches.unlink()
    proof.write_bytes(damaged)
    newer = {**HISTORY["bundle"], "version": "v2", "download_url": SOURCE + "/v2.rvp",
             "patch_metadata_version": "v2"}
    historical_cache.restore_history(tmp_path, {
        "old": HISTORY, "new": {**HISTORY, "bundle": newer},
    }, INVENTORY)
    assert proof.read_bytes() == damaged
    assert not patches.exists()
    new_proof, = (path for path in directory.rglob("*-extraction.json") if path != proof)
    assert json.loads(new_proof.read_bytes())["version"] == "v2"


def test_damaged_registered_input_does_not_block_other_snapshot_releases(tmp_path):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    original_raw = next(directory.rglob("*-patches-bundle.json"))
    original_raw.write_bytes(b"{")
    rows = {
        "old-url": {**HISTORY, "bundle": {**HISTORY["bundle"], "download_url": SOURCE + "/old"}},
        "v2": {**HISTORY, "bundle": {**HISTORY["bundle"], "version": "v2",
                                     "download_url": SOURCE + "/v2"}},
    }
    historical_cache.restore_history(tmp_path, rows, INVENTORY)
    assert len(read_index(directory / "sources.json")) == 2
    assert original_raw.read_bytes() == b"{"
    assert any(json.loads(p.read_bytes())["version"] == "v2"
               for p in directory.rglob("*-patches-bundle.json") if p != original_raw)


@pytest.mark.parametrize("conflict", [{"bundle_type": "Reseam"}, {"provider_digest": "new-etag"}])
def test_missing_patch_list_preserves_conflicting_extraction_record(tmp_path, conflict):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    patches = next(directory.rglob("*-patches-list.json"))
    proof = next(directory.rglob("*-extraction.json"))
    patches.unlink()
    record = {**json.loads(proof.read_bytes()), **conflict}
    proof.write_text(json.dumps(record))
    restore(tmp_path)
    assert not patches.exists()
    assert json.loads(proof.read_bytes()) == record


def test_restore_keeps_opaque_provider_digests_case_sensitive(tmp_path):
    item = {**HISTORY, "bundle": {**HISTORY["bundle"], "provider_digest": "etag-v1"}}
    historical_cache.restore_history(tmp_path, {"id": item}, INVENTORY)
    directory = tmp_path / "internal/cache/history"
    raw = next(directory.rglob("*-patches-bundle.json"))
    current = json.loads(raw.read_bytes())
    current["provider_digest"] = "ETAG-V1"
    raw.write_text(json.dumps(current))
    proof = next(directory.rglob("*-extraction.json"))
    proof.unlink()
    historical_cache.restore_history(tmp_path, {"id": item}, INVENTORY)
    assert not proof.exists()
    assert json.loads(raw.read_bytes()) == current


def test_rebuild_keeps_partial_bundle_input_with_conflicting_provider_digest(tmp_path):
    restore(tmp_path)
    configure_cleanup(tmp_path)
    directory = tmp_path / "internal/cache/history"
    registry = directory / "sources.json"
    key, = read_index(registry)
    raw = next(directory.rglob("*-patches-bundle.json"))
    partial = b'{"provider_digest":"new-provider-token"}'
    raw.write_bytes(partial)
    registry.unlink()
    registry.with_suffix(".json.gz").unlink()
    clean_inputs(tmp_path)
    assert key in read_index(registry)
    assert raw.read_bytes() == partial


@pytest.mark.parametrize("with_backup", [True, False])
def test_cleanup_preserves_proof_when_registry_points_to_wrong_folder(tmp_path, with_backup):
    restore(tmp_path)
    configure_cleanup(tmp_path)
    directory = tmp_path / "internal/cache/history"
    registry = directory / "sources.json"
    expected = read_index(registry)
    key, = expected
    raw = tmp_path / expected[key]["cache_path"]
    proof = raw.with_name(key + "-extraction.json")
    original = proof.read_bytes()
    raw.unlink()
    wrong = directory / "wrong-patch-bundles" / raw.name
    damaged = {key: {**expected[key], "cache_path": wrong.relative_to(tmp_path).as_posix()}}
    registry.write_text(json.dumps(damaged))
    if with_backup:
        clean_inputs(tmp_path)
        assert read_index(registry) == expected
    else:
        registry.with_suffix(".json.gz").unlink()
        with pytest.raises(ValueError, match="Cannot recover"):
            clean_inputs(tmp_path)
    assert proof.read_bytes() == original


@pytest.mark.parametrize("damaged", [
    b"{", b"null", b'{"version":"v1","patches":{}}', b'{"version":"v1","patches":[null]}',
    b'{"version":"v1","patches":[{"name":3}]}', b'{"version":{},"patches":[{"name":"One"}]}',
    '{"version":"v1","patches":[]}'.encode("utf-16"), pytest.param(NESTED_JSON, id="nested"),
])
@pytest.mark.parametrize("matching_checksum", [True, False])
def test_restore_damaged_patch_list_only_from_matching_checksum(
    tmp_path, damaged, matching_checksum
):
    restore(tmp_path)
    directory = tmp_path / "internal/cache/history"
    patches = next(directory.rglob("*-patches-list.json"))
    original = patches.read_bytes()
    proof = next(directory.rglob("*-extraction.json"))
    record = json.loads(proof.read_bytes())
    if not matching_checksum:
        record["patch_list_hash"] = "b" * 64
        proof.write_text(json.dumps(record))
    patches.write_bytes(damaged)
    restore(tmp_path)
    assert patches.read_bytes() == (original if matching_checksum else damaged)
    assert json.loads(proof.read_bytes()) == record


@pytest.mark.parametrize(("count", "metadata_version", "recover"), [
    (0, "v1", False), (1, "v1", True), (1, "older", False), (None, "v1", True),
])
def test_restore_missing_fallback_list_respects_recorded_count(
    tmp_path, count, metadata_version, recover
):
    item = {
        **HISTORY, "bundle": {**HISTORY["bundle"], "metadata_status": "unverified",
                              "extraction_status": "runtime_parsing_failure",
                              "patch_metadata_version": metadata_version},
    }
    history = {"fallback": item}
    historical_cache.restore_history(tmp_path, history, INVENTORY)
    directory = tmp_path / "internal/cache/history"
    patches = next(directory.rglob("*-patches-list.json"))
    proof = next(directory.rglob("*-extraction.json"))
    record = {**json.loads(proof.read_bytes()), "fallback_patch_count": count}
    proof.write_text(json.dumps(record))
    patches.unlink()
    historical_cache.restore_history(tmp_path, history, INVENTORY)
    assert patches.exists() == recover
    assert json.loads(proof.read_bytes()) == record
