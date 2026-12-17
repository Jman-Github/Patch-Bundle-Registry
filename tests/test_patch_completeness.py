import pytest
from test_generate_database import db, fixture, snapshot, write


@pytest.mark.parametrize("family", ["Morphe:V1", "ReVanced:v21", "ReVanced:v22", "Reseam"])
@pytest.mark.parametrize("completeness", [0, 1, 2])
def test_empty_lists_require_family_specific_proof_before_publication(
    tmp_path, family, completeness
):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        raw_path = folder / f"demo-{channel}-patches-bundle.json"
        raw = db.read_json(raw_path)
        raw["bundle_type"] = family
        write(raw_path, raw)
        path = folder / f"demo-{channel}-patches-list.json"
        patches = db.read_json(path)
        patches["patches"] = []
        write(path, patches)
        status_path = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(status_path)
        status.update(
            patch_list_hash=db.digest(path.read_bytes()), completeness_version=completeness
        )
        write(status_path, status)
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    verified = completeness >= (1 if family == "Reseam" else 2)
    assert rows[0]["metadata_status"] == ("verified" if verified else "unverified")
    assert rows[0]["need_patches_update"] is not verified


def test_retained_empty_history_also_loses_outdated_verification(tmp_path):
    folder = fixture(tmp_path)
    path, _ = snapshot(tmp_path, db.build_database(tmp_path))
    history = db.read_json(path / "history.json")
    for item in history.values():
        item["bundle"].update(patch_count=0, patch_completeness_version=1)
        item["patches"] = []
        item["patch_positions"] = []
    write(path / "history.json", history)
    for file in folder.iterdir():
        file.unlink()
    _, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert rows[0]["metadata_status"] == "unverified"
    assert rows[0]["need_patches_update"]


@pytest.mark.parametrize("completeness", [1, 2, 3, 4])
def test_morphe_helpers_require_public_loader_selection_proof(tmp_path, completeness):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        raw_path = folder / f"demo-{channel}-patches-bundle.json"
        raw = db.read_json(raw_path)
        raw["bundle_type"] = "Morphe:V1"
        write(raw_path, raw)
        path = folder / f"demo-{channel}-patches-list.json"
        patches = db.read_json(path)
        patches["patches"][0].update(
            name=None, display_name="Internal helper", loader_excluded=True
        )
        write(path, patches)
        status_path = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(status_path)
        status.update(
            patch_list_hash=db.digest(path.read_bytes()), completeness_version=completeness
        )
        write(status_path, status)
    path, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert rows[0]["metadata_status"] == ("verified" if completeness >= 4 else "unverified")
    assert rows[0]["patch_count"] == 0
    assert db.read_json(path / "packages.json") == []
    history = db.read_json(path / "history.json")
    assert all(item["patches"] == [] for item in history.values())
    helpers = [p for item in history.values() for p in item["internal_patches"]]
    assert helpers and all(p["display_name"] == "Internal helper" for p in helpers)


def test_helper_only_bundle_stays_verified_in_history_and_d1(tmp_path):
    from scripts.catalog_reconciliation import reconcile_retained_records
    from scripts.catalog_records import catalog_records

    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-patches-list.json"
        payload = db.read_json(path)
        payload["patches"] = [{"name": None, "loader_excluded": True}]
        write(path, payload)
        proof = folder / f"demo-{channel}-extraction.json"
        write(proof, {**db.read_json(proof), "patch_list_hash": db.digest(path.read_bytes())})

    for history_only in (False, True):
        if history_only:
            for path in folder.glob("*-patches-bundle.json"):
                path.unlink()
        directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
        bundle, = rows
        assert bundle["metadata_status"] == "verified"
        assert bundle["patch_count"] == 0
        assert not bundle["need_patches_update"]
        assert db.read_json(directory / "packages.json") == []
        _, records = catalog_records(tmp_path)
        retained = reconcile_retained_records(records)["bundle", bundle["id"]]
        assert retained["metadata_status"] == "verified"
        assert retained["patch_count"] == 0


def test_public_inventory_and_helpers_survive_history_restore_separately(tmp_path):
    from scripts.catalog_records import catalog_records
    from scripts.validate_database import validate

    folder = fixture(tmp_path)
    helper = {"name": None, "display_name": "Debug helper", "loader_excluded": True,
              "compatiblePackages": {"com.helper.only": None}}
    for channel in ("latest", "stable"):
        raw_path = folder / f"demo-{channel}-patches-bundle.json"
        raw = db.read_json(raw_path)
        raw["bundle_type"] = "Morphe:V1"
        write(raw_path, raw)
        patch_path = folder / f"demo-{channel}-patches-list.json"
        payload = db.read_json(patch_path)
        payload["patches"].insert(0, helper)
        write(patch_path, payload)
        status_path = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(status_path)
        status.update(patch_list_hash=db.digest(patch_path.read_bytes()), completeness_version=4)
        write(status_path, status)
    manifest = db.build_database(tmp_path, restore=False)
    validate(tmp_path)
    path, bundles = snapshot(tmp_path, manifest)
    assert bundles[0]["patch_count"] == 1
    assert bundles[0]["packages"] == ["com.video"]
    assert manifest["counts"]["patches"] == 1
    _, records = catalog_records(tmp_path)
    public = [row for (kind, _), row in records.items() if kind == "patch"]
    assert [patch["name"] for patch in public] == ["Hide ads"]
    assert public[0]["catalog_id"].endswith(":1")
    original_id = public[0]["id"]
    assert "com.helper.only" not in db.read_json(path / "patch-index.json")["packages"]
    history = db.read_json(path / "history.json")
    assert all(item["internal_patches"] == [helper] for item in history.values())
    for file in folder.iterdir():
        file.unlink()
    db.restore_catalog_cache(tmp_path)
    for cache in (tmp_path / "internal/cache").rglob("*-patches-list.json"):
        payload = db.read_json(cache)
        assert len(payload["patches"]) == 2
        assert helper in payload["patches"]
    _, rebuilt = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert rebuilt[0]["metadata_status"] == "verified"
    assert rebuilt[0]["patch_count"] == 1
    _, restored_records = catalog_records(tmp_path)
    assert [
        row["id"] for (kind, _), row in restored_records.items() if kind == "patch"
    ] == [original_id]


@pytest.mark.parametrize("retry", [False, True])
def test_legacy_morphe_inventory_keeps_unclassified_exports_private(tmp_path, retry):
    from scripts.catalog_records import catalog_records
    from scripts.refresh_app_metadata import fresh_packages

    folder = fixture(tmp_path)
    helper = {"name": None, "compatiblePackages": {"com.helper.only": ["1.0"]}}
    for channel in ("latest", "stable"):
        raw = folder / f"demo-{channel}-patches-bundle.json"
        write(raw, {**db.read_json(raw), "bundle_type": "Morphe:V1"})
        path = folder / f"demo-{channel}-patches-list.json"
        payload = db.read_json(path)
        payload["patches"].insert(0, helper)
        write(path, payload)
        proof = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(proof)
        status.update(bundle_type="Morphe:V1", runtime="app.morphe:morphe-patcher:2.8.2",
                      completeness_version=3, patch_list_hash=db.digest(path.read_bytes()))
        if retry:
            status.update(status="runtime_parsing_failure", runtime=None, completeness_version=0,
                          retained_audit_file_hash=status["file_hash"],
                          retained_audit_list_hash=status.pop("patch_list_hash"))
        write(proof, status)
    directory, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundle["metadata_status"] == "unverified" and bundle["need_patches_update"]
    assert bundle["packages"] == ["com.video"]
    assert set(fresh_packages(tmp_path)) == {"com.video"}
    item, = db.read_json(directory / "history.json").values()
    assert item["internal_patches"] == [helper] and item["patch_positions"] == [1]
    _, records = catalog_records(tmp_path)
    public = [row for (kind, _), row in records.items() if kind == "patch"]
    assert [row["name"] for row in public] == ["Hide ads"]
    assert public[0]["catalog_id"].endswith(":1")
    (tmp_path / "internal").rename(tmp_path / "previous-runner")
    db.restore_catalog_cache(tmp_path)
    assert db.read_json(path)["patches"] == payload["patches"]
    assert db.read_json(proof)["retained_audit_list_hash"] == db.digest(path.read_bytes())


@pytest.mark.parametrize(("sibling", "spelling"), [
    (0, "same"), (3, "same"), (5, "same"), (3, "case"), (3, "prefix"), (5, "case"),
    (3, "newer"),
])
@pytest.mark.parametrize("fallback", [False, True])
def test_bound_export_retry_survives_an_older_alias(tmp_path, sibling, spelling, fallback):
    check_export_retry(tmp_path, sibling, spelling, fallback, "named")


@pytest.mark.parametrize("sibling", [3, 6])
@pytest.mark.parametrize("inventory", ["empty", "helper"])
def test_bound_retry_without_public_names_survives_restore(tmp_path, sibling, inventory):
    check_export_retry(tmp_path, sibling, "same", False, inventory)


@pytest.mark.parametrize("spelling", ["same", "case", "prefix"])
@pytest.mark.parametrize("audited", ["latest", "stable"])
def test_empty_audit_survives_newer_embedded_fallback(tmp_path, spelling, audited):
    folder = fixture(tmp_path)
    checksum = "a" * 64
    newer = "2026-02-03T00:00:00Z"
    for channel in ("latest", "stable"):
        keep = channel == audited
        asset = folder / f"demo-{channel}-patches-bundle.json"
        if spelling == "prefix":
            digest = ("sha256:" if keep else "") + checksum
            write(asset, {**db.read_json(asset), "provider_digest": digest})
        path = folder / f"demo-{channel}-patches-list.json"
        proof = folder / f"demo-{channel}-extraction.json"
        if keep:
            write(path, {**db.read_json(path), "patches": []})
        write(proof, {
            **db.read_json(proof), "bundle_type": "ReVanced:v22", "runtime": None,
            "status": "runtime_timeout" if keep else "runtime_initialization_failure",
            "attempted_at": "2026-02-02T00:00:00Z" if keep else newer,
            "file_hash": checksum.upper() if not keep and spelling == "case" else checksum,
            "patch_list_hash": None, "retained_audit_file_hash": checksum,
            "retained_audit_list_hash": db.digest(path.read_bytes()),
            "completeness_version": 5 if keep else 0, "fallback_patch_count": None if keep else 1,
        })
    _, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundle["metadata_status"] == "unverified" and bundle["need_patches_update"]
    (tmp_path / "internal").rename(tmp_path / "previous-runner")
    db.restore_catalog_cache(tmp_path)
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-patches-list.json"
        restored = db.read_json(folder / f"demo-{channel}-extraction.json")
        assert db.read_json(path)["patches"] == []
        assert restored["status"] == "runtime_initialization_failure" and not restored["terminal"]
        assert restored["attempted_at"] == newer
        assert restored["retained_audit_file_hash"] == checksum
        assert restored["retained_audit_list_hash"] == db.digest(path.read_bytes())
        assert not restored["patch_list_hash"] and restored.get("fallback_patch_count") is None
        assert restored["completeness_version"] == 5


@pytest.mark.parametrize("timed_out", ["latest", "stable"])
@pytest.mark.parametrize(
    "case", ["named", "empty", "helper", "audited", "other", "fallback", "edited", "revision"]
)
def test_download_timeout_keeps_matching_export_audit(tmp_path, timed_out, case):
    from scripts.release_assets import catalog_file_hash

    folder = fixture(tmp_path)
    owner = "a" * 64
    observed = ("b" if case == "other" else "a") * 64
    retry = case in ("named", "empty", "helper", "revision")
    for channel in ("latest", "stable"):
        proof = folder / f"demo-{channel}-extraction.json"
        path = folder / f"demo-{channel}-patches-list.json"
        record = {**db.read_json(proof), "bundle_type": "ReVanced:v22"}
        if case == "revision":
            # Discovery updated both inputs before the deferred retry ran.
            raw = folder / f"demo-{channel}-patches-bundle.json"
            write(raw, {**db.read_json(raw), "provider_digest": "revision-2"})
            record["provider_digest"] = "revision-1" if channel == timed_out else "revision-2"
        if channel == timed_out:
            payload = db.read_json(path)
            retained = payload["patches"] + [{"name": "Second"}]
            if case == "empty":
                retained = []
            elif case == "helper":
                retained = [{"name": None, "loader_excluded": True}]
            write(path, {**payload, "patches": retained})
            record.update(
                status="artifact_download_timeout", file_hash=None, runtime=None,
                patch_list_hash=None, retained_audit_file_hash=owner.upper(),
                retained_audit_list_hash=db.digest(path.read_bytes()),
                attempted_at="2026-02-02T00:00:00Z", completeness_version=0 if retained else 5,
            )
            if case == "fallback":
                record["fallback_patch_count"] = len(retained)
            if case == "edited":
                record["retained_audit_list_hash"] = "0" * 64
        else:
            sibling = db.read_json(path)["patches"]
            record.update(file_hash=observed, completeness_version=6 if case == "audited" else 3,
                          attempted_at="2026-02-03T00:00:00Z")
        write(proof, record)
    _, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert bundle["metadata_status"] == ("unverified" if retry else "verified")
    assert bundle["file_hash"] == observed
    assert catalog_file_hash(bundle) == observed
    if case == "revision":
        assert bundle["extracted_provider_digest"] == "revision-2"
    assert bundle["need_patches_update"] is retry
    (tmp_path / "internal").rename(tmp_path / "previous-runner")
    db.restore_catalog_cache(tmp_path)
    for channel in ("latest", "stable"):
        path = folder / f"demo-{channel}-patches-list.json"
        restored = db.read_json(folder / f"demo-{channel}-extraction.json")
        assert db.read_json(path)["patches"] == (retained if retry else sibling)
        if case == "revision":
            assert restored["provider_digest"] == "revision-2"
            assert restored["file_hash"] == observed
        if retry:
            assert restored["status"] == "artifact_download_timeout" and not restored["terminal"]
            assert restored["retained_audit_file_hash"] == owner
            assert restored["retained_audit_list_hash"] == db.digest(path.read_bytes())
            assert restored["completeness_version"] == (0 if retained else 5)
            assert not restored["patch_list_hash"]
        else:
            assert restored["patch_list_hash"] == db.digest(path.read_bytes())


def check_export_retry(tmp_path, sibling, spelling, fallback, inventory):
    folder = fixture(tmp_path)
    proof = folder / "demo-latest-extraction.json"
    path = folder / "demo-latest-patches-list.json"
    patches = db.read_json(path)
    if inventory == "named":
        patches["patches"].append({"name": "Second"})
    elif inventory == "helper":
        patches["patches"] = [{"name": None, "loader_excluded": True}]
    else:
        patches["patches"] = []
    write(path, patches)
    status = db.read_json(proof)
    # The parser retains the old completeness only for an empty inventory.
    status["completeness_version"] = 5 if inventory == "empty" else 0
    status.update(status="runtime_parsing_failure", runtime=None, patch_list_hash=None,
                  bundle_type="ReVanced:v22", retained_audit_list_hash=db.digest(path.read_bytes()),
                  retained_audit_file_hash=status["file_hash"], attempted_at="2026-02-02T00:00:00Z")
    if fallback:
        status["fallback_patch_count"] = 2
    write(proof, status)
    history = tmp_path / "internal/cache/history"
    raw = history / "old-patch-bundles/old-stable-patches-bundle.json"
    write(history / "sources.json", {"old-stable": {
        "patches": "https://github.com/owner/demo", "alias": "demo", "historical": True,
        "cache_path": raw.relative_to(tmp_path).as_posix(),
    }})
    old = folder / "demo-stable-extraction.json"
    if spelling == "prefix":
        for channel, prefix in (("latest", "sha256:"), ("stable", "")):
            asset = folder / f"demo-{channel}-patches-bundle.json"
            write(asset, {**db.read_json(asset), "provider_digest": prefix + status["file_hash"]})
    checksum = status["file_hash"]
    write(old, {
        **db.read_json(old), "completeness_version": sibling, "bundle_type": "ReVanced:v22",
        "file_hash": checksum.upper() if spelling in ("case", "newer") else checksum,
        "attempted_at": "2026-02-03T00:00:00Z" if spelling == "newer" else "2026-02-01T00:00:00Z",
    })
    for file in folder.glob("demo-stable-*"):
        write(raw.parent / file.name.replace("demo-", "old-"), db.read_json(file))
        file.unlink()
    retry = sibling < 4 and not fallback
    directory, (bundle,) = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    item, = db.read_json(directory / "history.json").values()
    expected = 2 if inventory == "named" else 0
    assert len(item["patches"]) == (expected if retry else 1)
    assert bundle["need_patches_update"] is retry
    assert bundle["metadata_status"] == ("unverified" if retry else "verified")
    (tmp_path / "internal").rename(tmp_path / "previous-runner")
    db.restore_catalog_cache(tmp_path)
    restored = db.read_json(proof)
    if retry:
        assert restored["status"] == status["status"] and not restored["terminal"]
        assert restored["retained_audit_list_hash"] == db.digest(path.read_bytes())
        assert not restored["patch_list_hash"]
        assert db.read_json(path)["patches"] == patches["patches"]
    else:
        assert restored["completeness_version"] == sibling
        assert restored["patch_list_hash"] == db.digest(path.read_bytes())


def test_unexplained_missing_morphe_public_name_is_never_current_proof():
    from scripts.extraction_policy import patch_completeness_current

    assert not patch_completeness_current("Morphe:V1", 1, 4, [{"name": None}])
    assert not patch_completeness_current("Morphe:V1", 1, 4, [{"name": None, "hidden": True}])
    assert not patch_completeness_current("Reseam", 1, True, [{"name": "Public"}])
    assert patch_completeness_current("Reseam", 1, 1, [{"name": None, "hidden": True}])


def test_reseam_hidden_patches_isolated_from_public_catalog_and_survive_restore(tmp_path):
    from scripts.catalog_records import catalog_records
    from scripts.validate_database import validate

    folder = fixture(tmp_path)
    hidden_patch = {
        "name": None,
        "display_name": "Internal dependency",
        "hidden": True,
        "compatiblePackages": {"com.reseam.hidden.only": None},
    }
    for channel in ("latest", "stable"):
        raw_path = folder / f"demo-{channel}-patches-bundle.json"
        raw = db.read_json(raw_path)
        raw["bundle_type"] = "Reseam"
        write(raw_path, raw)
        patch_path = folder / f"demo-{channel}-patches-list.json"
        payload = db.read_json(patch_path)
        payload["patches"].insert(0, hidden_patch)
        write(patch_path, payload)
        status_path = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(status_path)
        status.update(patch_list_hash=db.digest(patch_path.read_bytes()), completeness_version=1)
        write(status_path, status)
    manifest = db.build_database(tmp_path, restore=False)
    validate(tmp_path)
    path, bundles = snapshot(tmp_path, manifest)
    assert bundles[0]["patch_count"] == 1
    assert bundles[0]["packages"] == ["com.video"]
    assert manifest["counts"]["patches"] == 1
    _, records = catalog_records(tmp_path)
    public = [row for (kind, _), row in records.items() if kind == "patch"]
    assert [patch["name"] for patch in public] == ["Hide ads"]
    assert public[0]["catalog_id"].endswith(":1")
    original_id = public[0]["id"]
    assert "com.reseam.hidden.only" not in db.read_json(path / "patch-index.json")["packages"]
    assert "com.reseam.hidden.only" not in [
        pkg["name"] for pkg in db.read_json(path / "packages.json")
    ]
    history = db.read_json(path / "history.json")
    assert all(item["internal_patches"] == [hidden_patch] for item in history.values())
    for file in folder.iterdir():
        file.unlink()
    db.restore_catalog_cache(tmp_path)
    for cache in (tmp_path / "internal/cache").rglob("*-patches-list.json"):
        payload = db.read_json(cache)
        assert len(payload["patches"]) == 2
        assert hidden_patch in payload["patches"]
    _, rebuilt = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert rebuilt[0]["metadata_status"] == "verified"
    assert rebuilt[0]["patch_count"] == 1
    _, restored_records = catalog_records(tmp_path)
    assert [
        row["id"] for (kind, _), row in restored_records.items() if kind == "patch"
    ] == [original_id]


@pytest.mark.parametrize("family,option", [
    ("Morphe:V1", {"type": "kotlin.collections.List<kotlin.String>", "default": "[A, B]"}),
    ("Morphe:V1", {"type": "kotlin.collections.List<kotlin.String>", "default": None,
                   "values": {"Pair": "[red, blue]"}}),
    ("Morphe:V1", {"type": "kotlin.IntArray?", "default": "[I@77de23e"}),
    ("ReVanced:v21", {"name": "sizes", "type": "kotlin.IntArray", "default": "[I@77de23e"}),
    ("ReVanced:v22", {"name": "flags", "type": "kotlin.BooleanArray",
                      "values": {"Both": "[Z@77de23e"}}),
    ("ReVanced:v21", {"name": "", "type": "kotlin.Any"}),
    ("ReVanced:v22", {"name": "  ", "key": "theme"}),
])
def test_legacy_option_shapes_require_one_new_extraction(family, option):
    from scripts.extraction_policy import patch_completeness_current

    old = [{"name": "Example", "options": [option]}]
    fixed = {**option, "name": "Theme", "default": ["A"], "values": {"Pair": ["A", "B"]}}
    current = [{"name": "Example", "options": [fixed]}]
    assert not patch_completeness_current(family, 1, 4, old)
    assert patch_completeness_current(family, 1, 4, current)
    assert patch_completeness_current(family, 1, 5, old)


def test_named_revanced_options_only_need_repair_for_the_key_alias_runtime():
    from scripts.extraction_policy import patch_completeness_current

    family = "ReVanced:v22"
    legacy = "app.revanced:revanced-patcher:21.1.0-dev.5"
    modern = "app.revanced:patcher-jvm:22.1.0-dev.1"
    named = {"name": "versionCode", "type": "kotlin.String"}
    patches = [{"name": "Patch", "options": [named]}]
    for version in (0, 4):
        assert not patch_completeness_current(family, 1, version, patches, runtime=legacy)
        assert patch_completeness_current(family, 1, version, patches, runtime=modern)
        assert patch_completeness_current(family, 1, version, patches)
    assert patch_completeness_current(family, 1, 5, patches, runtime=legacy)
    for other in ("Morphe:V1", "ReVanced:v21", "Reseam"):
        assert patch_completeness_current(other, 1, 4, patches, runtime=legacy)
    for options in ([], [{**named, "key": "versionCode"}], [{**named, "title": "Version code"}]):
        healthy = [{"name": "Patch", "options": options}]
        assert patch_completeness_current(family, 1, 4, healthy, runtime=legacy)


@pytest.mark.parametrize("kind,shadow,correct", [
    ("bool", "", False), ("boolean", "false", True),
    ("string", False, ""), ("path", [], "/example"), ("bool", 0, False),
    ("boolean", 0.0, True), ("bool", [], False), ("int", 0.5, 0),
    ("long", [], 1), ("float", [], 0.5),
    ("int", False, 0), ("integer", "", 1), ("long", True, 42),
    ("float", 0, 0.25), ("double", False, 1.0), ("number", "", 2.5),
    ("string_list", 0.0, []), ("string_list", "", ["one"]),
])
def test_legacy_reseam_default_getter_order_requires_only_one_repair(kind, shadow, correct):
    from scripts.extraction_policy import patch_completeness_current

    def current(default, version=1, runtime="builtin:reseam-jvm-inspector:1", option_type=kind):
        options = [{"type": option_type, "default": default}]
        patches = [{"name": "Example", "options": options}]
        return patch_completeness_current("Reseam", 1, version, patches, runtime=runtime)

    assert not current(shadow)
    assert current(correct)
    assert current(None)
    assert current(shadow, version=5)
    assert current(shadow, runtime="app.reseam:reseam:1.4.1")
    assert current("", option_type="string")
    assert current("", option_type="path")


@pytest.mark.parametrize("history_only", [False, True])
def test_legacy_reseam_default_requeues_current_and_retained_proofs(tmp_path, history_only):
    folder = fixture(tmp_path)
    for channel in ("latest", "stable"):
        raw = folder / f"demo-{channel}-patches-bundle.json"
        write(raw, {**db.read_json(raw), "bundle_type": "Reseam"})
        path = folder / f"demo-{channel}-patches-list.json"
        payload = db.read_json(path)
        payload["patches"][0]["options"] = [
            {"key": "enabled", "type": "bool", "default": False if history_only else ""}
        ]
        write(path, payload)
        proof = folder / f"demo-{channel}-extraction.json"
        status = db.read_json(proof)
        status.update(
            runtime="builtin:reseam-jvm-inspector:1", bundle_type="Reseam",
            patch_list_hash=db.digest(path.read_bytes()), completeness_version=1,
        )
        write(proof, status)

    if history_only:
        directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
        assert rows[0]["metadata_status"] == "verified"
        history = db.read_json(directory / "history.json")
        for item in history.values():
            item["patches"][0]["options"][0]["default"] = ""
        write(directory / "history.json", history)
        for raw in folder.glob("*-patches-bundle.json"):
            raw.unlink()

    directory, rows = snapshot(tmp_path, db.build_database(tmp_path, restore=False))
    assert rows[0]["metadata_status"] == "unverified"
    assert rows[0]["need_patches_update"]
    item, = db.read_json(directory / "history.json").values()
    assert item["retained_audit_file_hash"] == status["file_hash"]
    (tmp_path / "internal").rename(tmp_path / "previous-runner")
    db.restore_catalog_cache(tmp_path)
    restored, = (tmp_path / "internal/cache/history").rglob("*-extraction.json")
    record = db.read_json(restored)
    listing = restored.with_name(restored.name.replace("-extraction", "-patches-list"))
    assert not record["patch_list_hash"]
    assert db.inventory_owner(record, listing.read_bytes()) == status["file_hash"]
