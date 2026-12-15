import pytest

from scripts.catalog_reconciliation import reconcile_retained_records


def bundle(identifier, file_hash="a" * 64, **extra):
    return {
        "id": 1,
        "catalog_id": identifier,
        "source_id": "source",
        "version": "v1",
        "bundle_type": "Morphe:V1",
        "download_url": "https://test/patches.mpp",
        "file_hash": file_hash,
        "metadata_status": "verified",
        **extra,
    }


@pytest.mark.parametrize("retired_hash", ["a" * 64, "A" * 64])
def test_exact_artifact_aliases_are_removed_and_release_links_are_remapped(retired_hash):
    records = {
        ("bundle", "current"): bundle("current"),
        ("bundle", "retired"): bundle("retired", retired_hash, availability="unavailable"),
        ("patch", "retired:0"): {"bundle_id": "retired", "name": "Public patch"},
        ("patch", "current:0"): {"bundle_id": "current", "name": "Public patch"},
        ("patch_package", "1:1"): {"patch_id": "retired:0"},
        ("patch_package", "2:1"): {"patch_id": "current:0"},
        ("history_release", "release"): {"bundle_ids": ["retired", "current"]},
    }
    result = reconcile_retained_records(records)
    assert ("bundle", "retired") not in result
    assert ("patch", "retired:0") not in result
    assert ("patch_package", "1:1") not in result
    assert ("patch", "current:0") in result
    assert ("patch_package", "2:1") in result
    assert result["history_release", "release"]["bundle_ids"] == ["current"]


def test_distinct_historical_binaries_and_unproven_hashes_remain_recoverable():
    records = {
        ("bundle", "current"): bundle("current"),
        ("bundle", "replacement"): bundle("replacement", "b" * 64, availability="unavailable"),
        ("bundle", "unknown"): bundle(
            "unknown", None, availability="unavailable", metadata_status="unverified"
        ),
        ("bundle", "other-category"): bundle("other-category", is_prerelease=True),
    }
    assert reconcile_retained_records(records) == records


@pytest.mark.parametrize("missing_field", [False, True])
def test_retained_verified_inventory_requires_an_observed_binary_hash(missing_field):
    retired = bundle(
        "retired", None, patch_count=1, availability="unavailable",
        provider_digest="sha256:" + "a" * 64, patch_list_available=True,
    )
    if missing_field:
        del retired["file_hash"]
    patch = {"bundle_id": "retired", "name": "Readable patch", "metadata_status": "verified"}
    records = {("bundle", "retired"): retired, ("patch", "retired:0"): patch}

    result = reconcile_retained_records(records)

    assert result["bundle", "retired"] == {
        **retired, "metadata_status": "unverified", "patch_count": 0, "need_patches_update": True,
    }
    assert result["patch", "retired:0"] == {**patch, "metadata_status": "unverified"}
    assert reconcile_retained_records(result) == result


@pytest.mark.parametrize(
    "status", ["artifact_digest_mismatch", "runtime_parsing_failure", "verified"]
)
def test_rejected_download_cannot_merge_retained_bundles_or_link_a_recreated_tag(status):
    url = "https://test/patches.mpp"
    records = {}
    for key, checksum in (("first", "a" * 64), ("second", "b" * 64)):
        records["bundle", key] = bundle(
            key, "a" * 64, availability="unavailable", provider_digest="sha256:" + checksum,
            extraction_status="verified" if key == "first" else status,
            metadata_status="verified" if key == "first" or status == "verified" else "unverified",
        )
        records["history_release", key] = {
            "source_id": "source", "version": "v1", "availability": "unavailable",
            "bundle_ids": ["first", "second"],
            "bundle_assets": [{"url": url, "provider_digest": checksum}],
        }
    records["patch", "second:0"] = {"bundle_id": "second", "name": "Fallback patch"}

    result = reconcile_retained_records(records)

    assert result["bundle", "second"]["file_hash"] is None
    assert result["bundle", "second"]["metadata_status"] == "unverified"
    assert ("patch", "second:0") in result
    for key in ("first", "second"):
        assert result["history_release", key]["bundle_ids"] == [key]


@pytest.mark.parametrize("recorded", ["previous", None])
def test_retained_alias_with_a_stale_provider_revision_keeps_its_own_id(recorded):
    records = {
        ("bundle", "active"): bundle(
            "active", provider_digest="current", extracted_provider_digest="current"
        ),
        ("bundle", "retired"): bundle(
            "retired", availability="unavailable",
            provider_digest="replacement", extracted_provider_digest=recorded,
        ),
        ("history_release", "release"): {"bundle_ids": ["retired"]},
    }
    result = reconcile_retained_records(records)
    assert result["bundle", "retired"]["file_hash"] is None
    assert result["bundle", "retired"]["metadata_status"] == "unverified"
    assert result["history_release", "release"]["bundle_ids"] == ["retired"]


def test_invalid_compiler_archives_and_related_patches_are_not_kept_as_history():
    records = {
        ("bundle", "docs"): bundle("docs", download_url="https://test/patches-javadoc.mpp"),
        ("patch", "docs:0"): {"bundle_id": "docs"},
        ("history_release", "release"): {"bundle_ids": ["docs"]},
    }
    result = reconcile_retained_records(records)
    assert result == {("history_release", "release"): {"bundle_ids": []}}


def test_unavailable_upstream_history_reports_the_reason_and_retains_inventory(tmp_path):
    from scripts.release_archive import reconcile_archive
    from scripts.source_policy import save_availability

    url = "https://github.com/owner/repo"
    inventory = {"repo": {"patches": url}}
    first = reconcile_archive(tmp_path, inventory, {url: [{"id": 1, "tag_name": "v1"}]})
    save_availability(tmp_path, {url: "404: Not Found"})
    failed = reconcile_archive(tmp_path, inventory, {})
    assert failed["releases"] == first["releases"]
    assert failed["sources"][url]["upstream_count"] == 1
    assert failed["sources"][url]["status"] == "incomplete"
    assert failed["sources"][url]["error"].endswith("404: Not Found")


def test_release_keeps_its_archive_id_when_the_provider_adds_an_id_and_renames_the_tag(tmp_path):
    from scripts.release_archive import reconcile_archive

    url = "https://github.com/owner/repo"
    inventory = {"repo": {"patches": url}}

    def refresh(release):
        return reconcile_archive(tmp_path, inventory, {url: [release]})["releases"]

    original, = refresh({"tag_name": "v1"}).values()
    for tag in ("v1", "v1.0"):
        records = refresh({"id": 12, "tag_name": tag})
        assert set(records) == {original["id"]}
        assert records[original["id"]]["upstream_id"] == "12"
        assert records[original["id"]]["first_seen_at"] == original["first_seen_at"]
        assert records[original["id"]]["tag"] == tag

    # The numbered release retains its identity when another release takes its tag.
    new_release = {"tag_name": "v1.0"}
    renamed = {"id": 12, "tag_name": "v1.1"}
    for page in ([new_release, renamed], [renamed, new_release]):
        records = reconcile_archive(tmp_path, inventory, {url: page})["releases"]
        assert len(records) == 2
        assert records[original["id"]]["tag"] == "v1.1"
        assert all(row["availability"] == "available" for row in records.values())


@pytest.mark.parametrize("base, published, current", [
    ([(None, "v1")], [(2, "v1")], [(None, "1"), (1, "v1")]),
    ([(1, "v1")], [(1, "v2")], [(None, "v2")]),
    ([(1, "v1")], [(1, "v2")], [(None, "v1"), (None, "v2")]),
])
def test_rollback_and_resume_assign_the_same_ids_as_discovery(tmp_path, base, published, current):
    from scripts.catalog_reconciliation import rediscovered_releases
    from scripts.cloudflare_catalog import rollback_history
    from scripts.release_archive import reconcile_archive

    url = "https://github.com/owner/repo"
    path = tmp_path / "internal/cache/history/archive.json"

    def discover(page):
        data = [{"tag_name": tag, "id": number} for number, tag in page]
        return reconcile_archive(tmp_path, {"demo": {"patches": url}}, {url: data})["releases"]

    def records(rows):
        return {("history_release", key): row for key, row in rows.items()}

    original = discover(base)
    snapshot = path.read_bytes()
    tip = discover(published)
    expected = discover(current)
    path.write_bytes(snapshot)
    pending = discover(current)
    fresh = records(pending)
    history = rollback_history(fresh, records(original), records(tip), {url})
    retired = {key: {**row, "availability": "unavailable"}
               for key, row in {**records(original), **history}.items()}
    result = {key: row for (_, key), row in {**retired, **fresh}.items()}
    updates = rediscovered_releases(result, pending)
    resumed = {**result, **{k: row for k, row in pending.items() if k not in updates},
               **{row["id"]: row for row in updates.values() if row}}

    def identities(rows):
        return {
            k: (r["upstream_id"], r["availability"],
                r["tag"] if r["availability"] == "available" else None)
            for k, r in rows.items()
        }

    assert identities(result) == identities(resumed) == identities(expected)


def test_rollback_prefers_the_last_published_owner_of_a_reused_tag(tmp_path):
    from scripts.cloudflare_catalog import rollback_history
    from scripts.release_archive import reconcile_archive

    url = "https://github.com/owner/repo"
    path = tmp_path / "internal/cache/history/archive.json"

    def discover(number):
        data = [{"tag_name": "v1", "id": number}]
        result = reconcile_archive(tmp_path, {"demo": {"patches": url}}, {url: data})
        return {("history_release", key): row for key, row in result["releases"].items()}

    discover(1)
    base = discover(2)
    snapshot = path.read_bytes()
    tip = discover(1)
    path.write_bytes(snapshot)
    pending = discover(None)
    rollback_history(pending, base, tip, {url})
    current, = (r for r in pending.values() if r["availability"] == "available")
    assert current["upstream_id"] == "1"
    assert tip["history_release", current["id"]]["availability"] == "available"


@pytest.mark.parametrize("tag_first", [True, False])
def test_numeric_tag_and_another_releases_upstream_id_can_coexist(tmp_path, tag_first):
    from scripts.release_archive import reconcile_archive

    url = "https://github.com/owner/repo"
    inventory = {"repo": {"patches": url}}
    tag_only = {"tag_name": "12"}
    numbered = {"id": 12, "tag_name": "v2"}
    initial = tag_only if tag_first else numbered
    previous = reconcile_archive(tmp_path, inventory, {url: [initial]})
    original, = previous["releases"]
    for page in ([tag_only, numbered], [numbered, tag_only]):
        archive = reconcile_archive(tmp_path, inventory, {url: page})
        assert archive["sources"][url]["upstream_count"] == 2
        assert archive["releases"][original]["tag"] == initial["tag_name"]
        assert {row["tag"] for row in archive["releases"].values()} == {"12", "v2"}


@pytest.mark.parametrize(("reuse_url", "digests", "old_available"), [
    (False, False, False), (False, False, True), (True, True, True), (True, False, False),
])
def test_recreated_tag_links_each_release_to_its_own_assets(reuse_url, digests, old_available):
    old_url = "https://test/old.mpp"
    new_url = old_url if reuse_url else "https://test/new.mpp"
    old_hash, new_hash = "a" * 64, "b" * 64
    release = {"source_id": "source", "version": "v1"}
    records = {
        ("bundle", "old"): bundle(
            "old", old_hash, download_url=old_url,
            availability="available" if old_available else "unavailable",
            patcher_runtime="old-runtime",
        ),
        ("bundle", "new"): bundle(
            "new", new_hash, download_url=new_url, patcher_runtime="new-runtime",
        ),
        ("history_release", "old-release"): {
            **release, "availability": "unavailable", "bundle_ids": ["old", "new"],
            "bundle_assets": [{
                "url": old_url, "provider_digest": f"sha256:{old_hash}" if digests else None,
            }],
        },
        ("history_release", "new-release"): {
            **release, "availability": "available", "bundle_ids": ["old", "new"],
            "bundle_assets": [{
                "url": new_url, "provider_digest": f"sha256:{new_hash}" if digests else None,
            }],
        },
    }
    result = reconcile_retained_records(records)
    old_release = result["history_release", "old-release"]
    assert old_release["bundle_ids"] == ["old"]
    assert old_release["runtimes"] == ["old-runtime"]
    new_release = result["history_release", "new-release"]
    assert new_release["bundle_ids"] == ["new"]
    assert new_release["runtimes"] == ["new-runtime"]


@pytest.mark.parametrize("new_digest", ["A" * 64, "sha256:" + "a" * 64])
def test_recreated_tag_with_identical_bytes_keeps_category_specific_bundle_links(new_digest):
    url = "https://test/patches.mpp"
    records = {}
    for key, prerelease, digest in (("preview", True, "a" * 64), ("stable", False, new_digest)):
        records["bundle", key] = bundle(key, download_url=url, is_prerelease=prerelease)
        records["history_release", key] = {
            "source_id": "source", "version": "v1", "is_prerelease": prerelease,
            "availability": "unavailable" if prerelease else "available",
            "bundle_ids": ["preview", "stable"],
            "bundle_assets": [{"url": url, "provider_digest": digest}],
        }

    result = reconcile_retained_records(records)
    for key in ("preview", "stable"):
        assert result["history_release", key]["bundle_ids"] == [key]


def test_recreated_tag_keeps_both_release_links_to_the_same_binary():
    url = "https://test/patches.mpp"
    records = {
        ("bundle", "current"): bundle("current", download_url=url, is_prerelease=False,
                                      patcher_runtime="morphe"),
        ("bundle", "old"): bundle("old", download_url=url, is_prerelease=False,
                                  availability="unavailable", patcher_runtime="morphe"),
    }
    for key, availability, digest in (
        ("first", "unavailable", "A" * 64), ("second", "available", "sha256:" + "a" * 64),
    ):
        records["history_release", key] = {
            "source_id": "source", "version": "v1", "availability": availability,
            "is_prerelease": False, "bundle_ids": ["old" if key == "first" else "current"],
            "bundle_assets": [{"url": url, "provider_digest": digest}],
        }

    result = reconcile_retained_records(records)

    assert ("bundle", "old") not in result
    for key in ("first", "second"):
        row = result["history_release", key]
        assert row["bundle_ids"] == ["current"]
        assert row["runtimes"] == ["morphe"]
        assert row["bundle_types"] == ["Morphe:V1"]
    assert reconcile_retained_records(result) == result


def test_alias_cleanup_never_discards_the_only_verified_copy():
    records = {
        ("bundle", "current"): bundle("current", metadata_status="missing"),
        ("bundle", "retired"): bundle("retired", availability="unavailable"),
        ("patch", "retired:0"): {"bundle_id": "retired", "name": "Public patch"},
    }
    assert reconcile_retained_records(records) == records


def test_retired_d1_records_cannot_preserve_obsolete_empty_verification():
    records = {
        ("bundle", "retired"): bundle(
            "retired", availability="unavailable", patch_count=0, patch_completeness_version=1
        )
    }
    result = reconcile_retained_records(records)
    assert result["bundle", "retired"]["metadata_status"] == "unverified"
    assert result["bundle", "retired"]["need_patches_update"]


def test_unverified_reseam_proof_preserves_fallback_patches_without_trusting_them():
    records = {
        ("bundle", "retired"): bundle(
            "retired", bundle_type="Reseam", patch_count=1, availability="unavailable"
        ),
        ("patch", "retired:0"): {
            "bundle_id": "retired",
            "metadata_status": "verified",
            "name": "Fallback",
        },
    }
    result = reconcile_retained_records(records)
    assert result["bundle", "retired"]["metadata_status"] == "unverified"
    assert result["patch", "retired:0"]["metadata_status"] == "unverified"
    assert result["patch", "retired:0"]["name"] == "Fallback"


def test_alias_cleanup_preserves_the_only_available_fallback_list():
    records = {
        ("bundle", "current"): bundle(
            "current", metadata_status="missing", patch_list_available=False
        ),
        ("bundle", "retired"): bundle(
            "retired",
            metadata_status="unverified",
            availability="unavailable",
            patch_list_available=True,
        ),
        ("patch", "retired:0"): {"bundle_id": "retired", "name": "Only fallback patch"},
    }
    assert reconcile_retained_records(records) == records
    # Older retained records may lack the availability flag but still have patch rows.
    records["bundle", "retired"].pop("patch_list_available")
    assert reconcile_retained_records(records) == records


def test_retained_unnamed_morphe_metadata_is_repaired_without_discarding_named_cache():
    records = {
        ("bundle", "named"): bundle("named", patch_count=1, patch_completeness_version=1),
        ("patch", "named:0"): {"bundle_id": "named", "name": "Public patch"},
        ("bundle", "helper"): bundle(
            "helper", "b" * 64, patch_count=1, patch_completeness_version=2
        ),
        ("patch", "helper:0"): {"bundle_id": "helper", "name": None},
    }
    result = reconcile_retained_records(records)
    assert result["bundle", "named"]["metadata_status"] == "verified"
    assert result["bundle", "helper"]["need_patches_update"]
    assert result["bundle", "helper"]["metadata_status"] == "unverified"
    assert ("patch", "helper:0") in result


@pytest.mark.parametrize("availability", ["available", "unavailable"])
@pytest.mark.parametrize("stale_count", [2, 3, "3"])
def test_reported_counts_cannot_replace_stored_verified_patches(availability, stale_count):
    records = {
        ("bundle", "current"): bundle(
            "current", patch_count=stale_count, patch_list_available=False
        ),
        ("bundle", "other"): bundle("other", patch_count=2, availability=availability),
        ("patch", "other:0"): {"bundle_id": "other", "name": "Patch A"},
        ("patch", "other:1"): {"bundle_id": "other", "name": "Patch B"},
        ("patch_package", "2:1"): {"patch_id": "other:1"},
        ("history_release", "release"): {"bundle_ids": ["current", "other"]},
    }
    result = reconcile_retained_records(records)
    for key in (
        ("bundle", "other"), ("patch", "other:0"), ("patch", "other:1"), ("patch_package", "2:1")
    ):
        assert result[key] == records[key]
    assert "other" in result["history_release", "release"]["bundle_ids"]
    if availability == "unavailable":
        assert ("bundle", "current") in result
    assert reconcile_retained_records(result) == result


def test_alias_cleanup_does_not_count_hidden_helpers_as_public_inventory():
    records = {
        ("bundle", "current"): bundle("current", patch_count=1),
        ("patch", "current:0"): {"bundle_id": "current", "name": "Helper", "hidden": True},
        ("bundle", "other"): bundle("other", availability="unavailable", patch_count=1),
        ("patch", "other:0"): {"bundle_id": "other", "name": "Public patch"},
    }
    assert reconcile_retained_records(records) == records


@pytest.mark.parametrize(
    ("status", "reported", "keep_fallback"),
    [("unverified", 1, True), ("verified", 2, True), ("verified", 1, False)],
)
def test_only_complete_verification_supersedes_a_larger_fallback(status, reported, keep_fallback):
    records = {
        ("bundle", "current"): bundle("current", metadata_status=status, patch_count=reported),
        ("patch", "current:0"): {"bundle_id": "current", "name": "Patch A"},
        ("bundle", "other"): bundle(
            "other", availability="unavailable", metadata_status="unverified"
        ),
        ("patch", "other:0"): {"bundle_id": "other", "name": "Patch A"},
        ("patch", "other:1"): {"bundle_id": "other", "name": "Patch B"},
    }
    result = reconcile_retained_records(records)
    assert (("bundle", "other") in result) == keep_fallback
    assert (("patch", "other:1") in result) == keep_fallback


def test_alias_cleanup_preserves_a_richer_verified_inventory():
    records = {
        ("bundle", "current"): bundle("current", patch_count=1),
        ("patch", "current:0"): {"bundle_id": "current", "name": "Patch A"},
        ("bundle", "retired"): bundle("retired", availability="unavailable", patch_count=2),
        ("patch", "retired:0"): {"bundle_id": "retired", "name": "Patch A"},
        ("patch", "retired:1"): {"bundle_id": "retired", "name": "Patch B"},
        ("history_release", "release"): {"bundle_ids": ["current", "retired"]},
    }
    assert reconcile_retained_records(records) == records
    # Count the stored inventory too, since older records may lack patch_count.
    records["bundle", "current"].pop("patch_count")
    records["bundle", "retired"].pop("patch_count")
    assert reconcile_retained_records(records) == records


@pytest.mark.parametrize("status", ["artifact_download_timeout", "runtime_timeout"])
def test_only_unpublished_keys_can_recover_a_retired_bundle_id(status):
    from scripts.cloudflare_catalog import missing_bundle_aliases

    retired = bundle("retired", id=11, availability="unavailable", patch_list_available=True)
    owner = bundle(
        "current", None, id=22, provider_digest="b" * 64, metadata_status="missing",
        patch_list_available=False,
    )
    observed = {
        **owner, "provider_digest": "sha256:" + "a" * 64, "extraction_status": status,
        "file_hash": "a" * 64 if status == "runtime_timeout" else None,
    }
    current = {("bundle", "current"): observed}
    previous = {("bundle", "retired"): retired}
    assert missing_bundle_aliases(current, previous) == {"current": "retired"}
    previous["bundle", "current"] = owner
    assert not missing_bundle_aliases(current, previous)


def test_timeout_on_replacement_preserves_published_and_retired_ids(tmp_path, monkeypatch):
    import json

    from test_cloudflare_catalog import SOURCE, MemoryCloud, archive, release
    from test_generate_database import db, fixture, write

    from scripts import cloudflare_catalog as cloud
    from scripts.release_history import save_history

    monkeypatch.setattr(cloud, "ROOT", tmp_path)
    memory = MemoryCloud(tmp_path)
    folder = fixture(tmp_path)
    inventory = db.read_json(tmp_path / "config/sources.json")

    def publish(releases):
        archive(tmp_path, releases)
        save_history(tmp_path, inventory, {SOURCE: releases, "https://gitlab.com/team/empty": []})
        db.build_database(tmp_path, restore=False)
        memory.publish()
        return memory.publication_records(memory.document(memory.active()))[0]

    upstream = release(1, prerelease=False)
    asset = upstream["assets"][0]
    asset.update(name="demo.rvp", browser_download_url="https://example.test/demo.rvp")
    original = publish([upstream])
    retired, = (key for kind, key in original if kind == "bundle")
    publish([])

    # The recreated tag gets a different ID before its first successful download.
    upstream["id"] = 2
    for path in folder.glob("*-patches-list.json"):
        path.unlink()

    def timeout(checksum):
        asset["digest"] = "sha256:" + checksum
        for raw in folder.glob("*-patches-bundle.json"):
            write(raw, {**db.read_json(raw), "provider_digest": asset["digest"]})
            proof = raw.with_name(raw.name.replace("-patches-bundle", "-extraction"))
            write(proof, {
                **db.read_json(proof), "status": "artifact_download_timeout", "runtime": None,
                "file_hash": None, "patch_list_hash": None, "provider_digest": asset["digest"],
            })
        return publish([upstream])

    before = timeout("b" * 64)
    current, = (key for kind, key in before if kind == "bundle" and key != retired)
    owner = before["bundle", current]
    assert owner["metadata_status"] == "missing" and owner["is_latest"]
    assert before["bundle", retired]["availability"] == "unavailable"

    rows = timeout("a" * 64)
    assert rows["source", owner["source_id"]]["bundles"] == [current]
    assert rows["bundle", current]["id"] == owner["id"]
    assert rows["bundle", retired] == before["bundle", retired]
    assert rows["patch", retired + ":0"] == original["patch", retired + ":0"]
    for key, link in original.items():
        if key[0] == "patch_package":
            assert rows[key] == link
    document = memory.document(memory.active())
    assert document["patch_indexes_aligned"]
    files = cloud.document_files(document)
    assert json.loads(memory.verified_blob(files["ids.json"]))["bundle"] == {current: owner["id"]}
    assert set(json.loads(memory.verified_blob(files["history.json"]))) == {current}
