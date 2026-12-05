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
